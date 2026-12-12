"""Regression test for gr172130 — the worktree auto-reaper deleting a live
session's worktree because nothing ever acquired the `git worktree lock` its
liveness check depends on, PLUS the follow-up bug in the first fix attempt:
``scripts/hooks/session-start-lock.sh`` identified the durable session
process by a `*claude*` SUBSTRING match on a process's full command line.
Every worktree's own path is ``.claude/worktrees/<name>/...``, so a
short-lived intermediate wrapper invoked with that path in its own argv (a
shell-snapshot loader, etc.) also matches — and if the ancestry walk hits
that transient wrapper before the real session process, it locks the
worktree to a pid that's already gone by the time anything checks it,
producing an immediate ``dead-lock#<pid>`` that a sibling session's reaper
then deletes out from under the still-live session. Exactly the bug the
hook exists to fix, reintroduced.

Exercises the REAL ``scripts/inflight``, ``scripts/reap-worktrees``, and
``scripts/hooks/session-start-lock.sh`` (copied byte-for-byte into a
throwaway repo — never reimplemented here) against a synthetic multi-worktree
repo that mirrors the ``/land`` squash-merge-then-reset shape, PLUS a
synthetic process tree that mirrors the real ancestry shape (durable
"session" process -> transient path-embedding wrapper -> hook script).
Confirms:

- ``session-start-lock.sh``, run under a controlled process tree with a
  transient wrapper whose OWN command line embeds the worktree's path (the
  exact shape that broke the substring-based walk), locks the worktree to
  the DURABLE process's pid — identified by exact executable-basename match,
  not a command-line substring — never the wrapper's,
- that lock protects a merged+clean worktree from ``scripts/reap-worktrees``
  while the locking pid is alive (the original fix), and
- once that pid is dead, the SAME worktree is still reaped — the fix must
  not neuter legitimate orphan cleanup (``dead-lock#<pid>`` stays
  ``safe_remove``, per ``scripts/inflight``'s ``session_field``).

No DB / MCP fixtures involved — pure git + the three shipped scripts.

Also covers gr256469's follow-up bugs, both about a NESTED `claude -p` (one
inherits the caller's cwd + hook wiring, so its own SessionStart/SessionEnd
fire this repo's hooks too) stepping on the REAL session's lock:

- ``session-start-lock.sh`` run from underneath an already-locked live outer
  session must leave that lock alone instead of re-locking to itself
  (``test_nested_session_start_does_not_steal_outer_lock``).
- ``session-end-reap.sh`` run as a nested session must not drop a live
  outer session's lock (nor, therefore, reap the tree out from under it)
  (``test_nested_session_end_does_not_unlock_or_reap_outer_session``) — but
  a lock naming an actually-dead pid must still be released and the tree
  still reaped normally (``test_session_end_reap_still_reaps_dead_lock``),
  proving the fix doesn't neuter legitimate cleanup.

These exercise the real ``scripts/lib/session-lock.sh`` + real
``scripts/hooks/session-end-reap.sh`` (also staged byte-for-byte, alongside
the three already listed above) under the same synthetic-process-tree
technique.

Also covers gr260192's hardening of the two open proposals in
``docs/backlog/reaper-removed-live-session-worktree.md`` (1: grace-period
re-verify right before removal; 2: a fresh ``.claude/purpose`` tripwire),
against the real ``scripts/reap-worktrees`` staged into a SEPARATE small
fixture (``guard_repo``, below) rather than ``repo_trio`` — it needs a
``.gitignore`` for ``.claude/*`` (mirroring this repo's own) so writing
``.claude/purpose`` into the throwaway worktree doesn't itself make it
"dirty" via an untracked file and mask what's actually being tested.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests._uv_scripts import run_uv_script

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="git worktree lock + the shipped bash scripts are POSIX-only",
)

REPO_ROOT = Path(__file__).resolve().parents[1]
INFLIGHT_SRC = REPO_ROOT / "scripts" / "inflight"
REAP_SRC = REPO_ROOT / "scripts" / "reap-worktrees"
REAP_DB_SRC = REPO_ROOT / "scripts" / "reap-test-dbs"
COMPOSE_PROJECT_LIB_SRC = REPO_ROOT / "scripts" / "lib" / "compose-project.sh"
LOCK_HOOK_SRC = REPO_ROOT / "scripts" / "hooks" / "session-start-lock.sh"
SESSION_END_HOOK_SRC = REPO_ROOT / "scripts" / "hooks" / "session-end-reap.sh"
SESSION_LOCK_LIB_SRC = REPO_ROOT / "scripts" / "lib" / "session-lock.sh"
SUBAGENT_TASK_STATE_SRC = REPO_ROOT / "scripts" / "hooks" / "subagent-task-state.py"
TAKE_AGENT_SRC = REPO_ROOT / "scripts" / "take-agent"


def _test_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PRECIS_NO_AUTOREAP", None)  # the escape hatch must be OFF here
    env.pop("PRECIS_NO_CI_REF_REAP", None)  # ditto, for the gate-ref sweep
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "UV_NO_SYNC": "1",
        }
    )
    return env


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=_test_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, (
        f"cmd failed: {cmd}\nstdout: {result.stdout}\nstderr: {result.stderr}"
    )
    return result


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return _run(["git", *args], cwd)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _bucket_for(json_blob: str, path: Path) -> dict:
    data = json.loads(json_blob)
    target = os.path.realpath(str(path))
    for wt in data["worktrees"]:
        if os.path.realpath(wt["path"]) == target:
            return wt
    raise AssertionError(f"{path} not found in inflight --json output: {json_blob}")


def _lock_reason_for(primary: Path, worktree: Path) -> str | None:
    """Parse `git worktree list --porcelain` for `worktree`'s `locked <reason>`
    line, the same shape scripts/inflight's session_field() parses."""
    out = _git(primary, "worktree", "list", "--porcelain").stdout
    target = os.path.realpath(str(worktree))
    blocks = out.split("\n\n")
    for block in blocks:
        lines = block.splitlines()
        if not lines or not lines[0].startswith("worktree "):
            continue
        if os.path.realpath(lines[0][len("worktree ") :]) != target:
            continue
        for line in lines[1:]:
            if line.startswith("locked"):
                return line[len("locked") :].strip()
        return None
    return None


def _pid_written(path: Path) -> bool:
    """``echo $$ > file`` truncates before it writes: a reader that only
    checks ``exists()`` can see the empty file on a loaded host and fail
    ``int('')``. Wait for the content, not the inode."""
    return path.exists() and bool(path.read_text(encoding="utf-8").strip())


def _wait_for(predicate, timeout: float = 10.0, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _make_fake_claude_binary(tmp_path: Path) -> Path:
    """An executable that runs as a real `bash` process whose `comm` reads
    exactly "claude" — what the real Claude Code process presents as
    (`ps -o comm=` / `/proc/<pid>/comm`). How `comm` gets set differs per
    OS, so the shape does too:

    - Linux (the authoritative `scripts/test` container): `comm` comes
      from the exec'd file's own name — a `bash` binary copied to a file
      literally named "claude" and run DIRECTLY (never through a `#!`
      shebang indirection, which reports the interpreter's name instead).
    - Darwin: `comm` shows argv[0] instead of the exec'd file's name, and
      a COPY of /bin/bash is SIGKILL'd at exec — macOS launch constraints
      bind Apple platform binaries to their signed path (gr514910). A
      SYMLINK to /bin/bash named "claude" gets both: the binary runs from
      its signed path, while argv[0] is the symlink's own path, so
      `comm`'s basename reads "claude" — and it's a direct exec, no
      `#!/bin/sh` hop whose transient `comm` an ancestor walk could
      catch mid-start.

    Two things that do NOT work:
      - `exec -a claude <cmd>` on Linux only overrides argv[0] (visible
        in `ps args`); `comm` still reports the real executable's own
        basename.
      - naming a `#!/usr/bin/env bash` SCRIPT "claude" and exec'ing it
        directly: the shebang indirection makes `comm` the interpreter's
        name ("bash"), not the script's own file name — and a script
        holds no way to rename itself on Linux anyway.
    """
    claude_bin = tmp_path / "claude"
    if sys.platform == "darwin":
        # No chmod: it would land on the symlink's TARGET (/bin/bash),
        # which this user may not touch — the link itself needs none.
        claude_bin.symlink_to(shutil.which("bash") or "/bin/bash")
    else:
        shutil.copy(shutil.which("bash") or "/bin/bash", claude_bin)
        claude_bin.chmod(0o755)
    return claude_bin


@pytest.fixture
def repo_trio(tmp_path: Path) -> dict[str, Path]:
    """A throwaway git repo with three worktrees: primary, A, and B — B
    nested under ``primary/.claude/worktrees/B``, mirroring this repo's real
    layout (``session-start-lock.sh`` no-ops on anything not under
    ``.claude/worktrees/``).

    B is set up to mirror ``scripts/ship``'s squash-merge-then-reset: a real
    branch commit gets squash-merged into main, then B's own branch is
    hard-reset onto that shipped main -- merged (tip is an ancestor of main)
    AND clean, exactly the state a just-shipped worktree is left in (the
    trigger for the bug).
    """
    primary = tmp_path / "primary"
    primary.mkdir()
    _git(primary, "init", "-q", "-b", "main")

    scripts_dir = primary / "scripts"
    hooks_dir = scripts_dir / "hooks"
    lib_dir = scripts_dir / "lib"
    hooks_dir.mkdir(parents=True)
    lib_dir.mkdir(parents=True)
    shutil.copy2(INFLIGHT_SRC, scripts_dir / "inflight")
    shutil.copy2(REAP_SRC, scripts_dir / "reap-worktrees")
    (scripts_dir / "lib").mkdir(exist_ok=True)
    for name in ("git-network.sh", "git_network.py"):
        shutil.copy2(REPO_ROOT / "scripts/lib" / name, scripts_dir / "lib" / name)
    shutil.copy2(TAKE_AGENT_SRC, scripts_dir / "take-agent")
    shutil.copy2(LOCK_HOOK_SRC, hooks_dir / "session-start-lock.sh")
    shutil.copy2(SESSION_END_HOOK_SRC, hooks_dir / "session-end-reap.sh")
    shutil.copy2(SUBAGENT_TASK_STATE_SRC, hooks_dir / "subagent-task-state.py")
    # scripts/lib/session-lock.sh: sourced (guarded, `[ -f ... ] && source
    # ...`) by both hooks above. Staging it here is what makes the
    # gr256469 nested-session guards in those hooks actually engage in this
    # throwaway repo instead of silently no-op'ing (the guarded source
    # degrading gracefully for an older checkout without the file) — the new
    # nested-session tests below would go green for the wrong reason
    # (guard never firing at all) if this were left unstaged.
    shutil.copy2(SESSION_LOCK_LIB_SRC, lib_dir / "session-lock.sh")
    (scripts_dir / "inflight").chmod(0o755)
    (scripts_dir / "reap-worktrees").chmod(0o755)
    (scripts_dir / "take-agent").chmod(0o755)
    (hooks_dir / "session-start-lock.sh").chmod(0o755)
    (hooks_dir / "session-end-reap.sh").chmod(0o755)
    (primary / "README.md").write_text("root\n", encoding="utf-8")
    _git(primary, "add", "-A")
    _git(primary, "commit", "-q", "-m", "initial")

    a = primary / ".claude" / "worktrees" / "A"
    b = primary / ".claude" / "worktrees" / "B"
    _git(primary, "worktree", "add", "-q", "-b", "worktree-A", str(a), "main")
    _git(primary, "worktree", "add", "-q", "-b", "worktree-B", str(b), "main")

    # B does real work...
    (b / "feature.txt").write_text("feature work\n", encoding="utf-8")
    _git(b, "add", "-A")
    _git(b, "commit", "-q", "-m", "feature work")

    # ...which /land squash-merges into main...
    _git(primary, "merge", "-q", "--squash", "worktree-B")
    _git(primary, "commit", "-q", "-m", "feature work (squashed)")

    # ...then resets B's branch onto the shipped main (scripts/ship's step 6):
    # merged + clean, the exact trigger state for the reaper. Worktrees of one
    # repo share the ref namespace, so "main" is directly visible from B.
    _git(b, "reset", "-q", "--hard", "main")

    return {"primary": primary, "a": a, "b": b}


def test_session_start_lock_locks_durable_pid_not_transient_wrapper(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    """Directly exercises scripts/hooks/session-start-lock.sh (not a
    hand-crafted `git worktree lock`) under a synthetic process tree shaped
    like the real ancestry: a durable process presenting as `comm == claude`
    (the actual session), with a SEPARATE, SHORT-LIVED wrapper process in
    between whose own command line embeds the worktree's `.claude/worktrees`
    path — the exact shape that broke the old `*claude*` substring walk,
    since the wrapper's argv contains that substring too.

    A regression back to substring matching makes this fail: it would lock
    B to the wrapper's pid, which is already dead by the time we assert.
    """
    primary, b = repo_trio["primary"], repo_trio["b"]
    hook = b / "scripts" / "hooks" / "session-start-lock.sh"
    claude_bin = _make_fake_claude_binary(tmp_path)

    # Scratch dir OUTSIDE the worktree — anything written inside `b` itself
    # would show up as an untracked file and make it "dirty", which would
    # break the merged+CLEAN invariant the reap/inflight bucketing (and the
    # sibling test) depends on. `cwd=b` below is what makes the hook resolve
    # `HERE` to `b` regardless of where these control files physically live.
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    claude_pid_file = scratch / "claude.pid"
    wrapper_pid_file = scratch / "wrapper.pid"

    # The durable "session" process: a real `bash` binary run directly as a
    # file named "claude" (see `_make_fake_claude_binary`), so its `comm` is
    # exactly "claude", matching the real Claude Code process. It spawns a
    # wrapper as a genuine CHILD (a trailing `;:` after the hook call
    # prevents bash from tail-call-exec'ing the hook in the wrapper's own
    # place, so the wrapper is a real, separate, short-lived pid — not
    # collapsed into the hook's pid). The wrapper's own command line embeds
    # the worktree's `.claude/worktrees/B` path (via `cd`/the hook's own
    # path argument), exactly like a real shell-snapshot wrapper whose argv
    # happens to mention the worktree it's running in.
    inner = scratch / "inner_session.sh"
    inner.write_text(
        f"""echo $$ > "{claude_pid_file}"
bash -c 'echo $$ > "{wrapper_pid_file}"; cd "{b}" && bash "{hook}"; :'
sleep 60
""",
        encoding="utf-8",
    )
    inner.chmod(0o755)

    proc = subprocess.Popen(
        [str(claude_bin), str(inner)],
        cwd=str(b),
        env=_test_env(),
    )
    try:
        assert _wait_for(lambda: _pid_written(claude_pid_file)), (
            "durable pid never recorded"
        )
        assert _wait_for(lambda: _pid_written(wrapper_pid_file)), (
            "wrapper pid never recorded"
        )
        durable_pid = int(claude_pid_file.read_text(encoding="utf-8").strip())
        wrapper_pid = int(wrapper_pid_file.read_text(encoding="utf-8").strip())

        # `claude_bin` is exec'd directly by Popen (no intervening shell),
        # so the Popen'd pid IS the "claude"-named process.
        assert durable_pid == proc.pid, (durable_pid, proc.pid)
        assert wrapper_pid != durable_pid

        assert _wait_for(lambda: _lock_reason_for(primary, b) is not None), (
            "session-start-lock.sh never locked the worktree"
        )
        reason = _lock_reason_for(primary, b)
        assert reason is not None
        assert reason == f"pid {durable_pid}", (
            f"expected lock on the durable session pid {durable_pid}, "
            f"got {reason!r} (wrapper pid was {wrapper_pid}) — the ancestry "
            "walk locked onto a transient wrapper instead of the durable "
            "session process"
        )

        # The wrapper is genuinely transient: it's gone shortly after the
        # hook returns, unlike the durable pid the lock actually recorded.
        assert _wait_for(lambda: not _pid_alive(wrapper_pid), timeout=5.0)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    _git(primary, "worktree", "unlock", str(b))


@pytest.mark.slow  # 61s in the 2026-09-26 gate profile (sleeps, not compute)
@pytest.mark.nightly(
    reason="61 s at run 42354225792 (me580555, gate-s2): tests >=30 s run on the nightly FULL shape (the gate's soak also deselects -m 'not nightly'), off the 5-minute gate"
)
def test_live_locked_session_survives_reap_then_dead_lock_is_still_reaped(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    primary, a, b = repo_trio["primary"], repo_trio["a"], repo_trio["b"]
    inflight = a / "scripts" / "inflight"
    reap = a / "scripts" / "reap-worktrees"
    hook = b / "scripts" / "hooks" / "session-start-lock.sh"
    claude_bin = _make_fake_claude_binary(tmp_path)

    # Scratch dir OUTSIDE the worktree — see the sibling test for why
    # (writing control files inside `b` would make it "dirty" and break the
    # merged+clean bucketing this test asserts on).
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    # A background process standing in for a live session sitting in B,
    # presenting as `comm == claude` so it's the pid session-start-lock.sh's
    # (real, unmodified) ancestry walk actually resolves to — running the
    # real hook, not hand-crafting `git worktree lock` as the prior version
    # of this test did.
    inner = scratch / "inner_session.sh"
    inner.write_text(
        f"""bash "{hook}"
sleep 120
""",
        encoding="utf-8",
    )
    inner.chmod(0o755)

    proc = subprocess.Popen(
        [str(claude_bin), str(inner)],
        cwd=str(b),
        env=_test_env(),
    )
    try:
        assert _wait_for(lambda: _lock_reason_for(primary, b) is not None), (
            "session-start-lock.sh never locked the worktree"
        )
        reason = _lock_reason_for(primary, b)
        assert reason == f"pid {proc.pid}", reason

        json_out = _run(["bash", str(inflight), "--json"], a).stdout
        bucket = _bucket_for(json_out, b)
        assert bucket["verdict"] == "merged", bucket
        assert bucket["session"] == f"live#{proc.pid}", bucket
        assert bucket["bucket"] == "live_session", bucket

        # Real reap-worktrees, run from a DIFFERENT worktree (A).
        result = subprocess.run(
            ["bash", str(reap)],
            cwd=str(a),
            env=_test_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.returncode == 0, result.stderr

        # B must still exist — the live session protects it.
        assert b.exists()
        wt_list = _git(primary, "worktree", "list", "--porcelain").stdout
        assert str(b) in wt_list
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)

    for _ in range(50):
        if not _pid_alive(proc.pid):
            break
        time.sleep(0.1)
    assert not _pid_alive(proc.pid), "background pid did not die in time"

    # Negative case: same merged+clean B, same lock reason, but the locking
    # pid is now dead -> inflight must flip it to dead-lock (still reapable),
    # proving the fix doesn't neuter legitimate orphan reaping.
    json_out = _run(["bash", str(inflight), "--json"], a).stdout
    bucket = _bucket_for(json_out, b)
    assert bucket["session"] == f"dead-lock#{proc.pid}", bucket
    assert bucket["bucket"] == "safe_remove", bucket

    result = subprocess.run(
        ["bash", str(reap)],
        cwd=str(a),
        env=_test_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr

    assert not b.exists()
    wt_list = _git(primary, "worktree", "list", "--porcelain").stdout
    assert str(b) not in wt_list


def test_nested_session_start_does_not_steal_outer_lock(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    """gr256469: a nested `claude -p`'s own SessionStart fires this hook
    too, from underneath the real interactive session that already holds
    the lock. The ancestry walk from THAT invocation resolves to the
    nested process itself (the nearest comm==claude ancestor) — so without
    the lock_pid_for/is_ancestor guard, the unconditional unlock-then-lock
    below steals the lock from the live outer session and hands it to the
    nested one-shot, which exits moments later and leaves a dead-lock a
    sibling's reaper then deletes the still-live tree out from under. This
    is the exact mechanism behind gr256469's 1497-file loss.
    """
    primary, b = repo_trio["primary"], repo_trio["b"]
    hook = b / "scripts" / "hooks" / "session-start-lock.sh"
    claude_bin = _make_fake_claude_binary(tmp_path)

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    outer_pid_file = scratch / "outer.pid"
    nested_pid_file = scratch / "nested.pid"

    # Nested: also comm==claude (a real nested `claude -p` presents that
    # way too), records its own pid, then fires the same hook again — the
    # shape that broke the pre-fix unconditional unlock/lock.
    nested_inner = scratch / "nested_inner.sh"
    nested_inner.write_text(
        f"""echo $$ > "{nested_pid_file}"
bash "{hook}"
""",
        encoding="utf-8",
    )
    nested_inner.chmod(0o755)

    # Outer: a durable comm==claude process that locks B to ITSELF first
    # (the real starting state — an interactive session already holds the
    # lock) and only THEN spawns the nested comm==claude child as a genuine
    # OS child of itself, mirroring a nested `claude -p` inheriting the
    # outer session's cwd/hook wiring and running underneath it in the
    # process tree.
    outer_inner = scratch / "outer_inner.sh"
    outer_inner.write_text(
        f"""echo $$ > "{outer_pid_file}"
bash "{hook}"
"{claude_bin}" "{nested_inner}"
sleep 60
""",
        encoding="utf-8",
    )
    outer_inner.chmod(0o755)

    proc = subprocess.Popen(
        [str(claude_bin), str(outer_inner)],
        cwd=str(b),
        env=_test_env(),
    )
    try:
        assert _wait_for(lambda: _pid_written(outer_pid_file)), (
            "outer pid never recorded"
        )
        outer_pid = int(outer_pid_file.read_text(encoding="utf-8").strip())
        assert outer_pid == proc.pid

        assert _wait_for(lambda: _lock_reason_for(primary, b) == f"pid {outer_pid}"), (
            "outer session-start-lock.sh never locked B to itself"
        )

        assert _wait_for(lambda: _pid_written(nested_pid_file)), (
            "nested pid never recorded"
        )
        nested_pid = int(nested_pid_file.read_text(encoding="utf-8").strip())
        assert nested_pid != outer_pid

        # The nested claude_bin process is run in the foreground of
        # outer_inner.sh (no trailing `&`), so it's gone once outer_inner
        # moves on to `sleep 60` — give it a moment to actually finish.
        assert _wait_for(lambda: not _pid_alive(nested_pid), timeout=10.0), (
            "nested claude process never exited"
        )

        reason = _lock_reason_for(primary, b)
        assert reason == f"pid {outer_pid}", (
            f"expected the lock to still name the OUTER session pid "
            f"{outer_pid}, got {reason!r} (nested pid was {nested_pid}) — "
            "the nested SessionStart invocation stole the lock"
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    _git(primary, "worktree", "unlock", str(b))


def test_nested_session_end_does_not_unlock_or_reap_outer_session(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    """gr256469: mirrors the SessionStart guard above for SessionEnd. A
    nested `claude -p`'s own SessionEnd also fires session-end-reap.sh —
    while the REAL interactive session that holds the lock is still alive
    and sitting in the tree. The pre-fix hook unconditionally unlocked
    BEFORE its bucket check, so by the time inflight ran, the tree looked
    unlocked+merged+clean and got removed out from under the still-live
    outer session. B is already merged+clean (see repo_trio) — exactly the
    trigger shape scripts/ship leaves a just-shipped worktree in.
    """
    primary, b = repo_trio["primary"], repo_trio["b"]
    hook = b / "scripts" / "hooks" / "session-end-reap.sh"
    claude_bin = _make_fake_claude_binary(tmp_path)

    # Outer: any live process standing in for the real interactive session.
    # Doesn't need comm==claude itself — the SessionEnd guard only compares
    # the LOCK's pid against the pid the nested hook resolves to, it never
    # walks looking for an ancestor the way the SessionStart guard does.
    outer = subprocess.Popen(["sleep", "120"], env=_test_env())
    try:
        outer_pid = outer.pid
        _git(primary, "worktree", "lock", str(b), "--reason", f"pid {outer_pid}")
        assert _lock_reason_for(primary, b) == f"pid {outer_pid}"

        scratch = tmp_path / "scratch"
        scratch.mkdir()
        nested_pid_file = scratch / "nested.pid"
        payload_file = scratch / "payload.json"
        payload_file.write_text(
            json.dumps({"reason": "logout", "cwd": str(b)}), encoding="utf-8"
        )

        inner = scratch / "inner.sh"
        inner.write_text(
            f"""echo $$ > "{nested_pid_file}"
cat "{payload_file}" | bash "{hook}"
""",
            encoding="utf-8",
        )
        inner.chmod(0o755)

        nested = subprocess.Popen(
            [str(claude_bin), str(inner)],
            cwd=str(b),
            env=_test_env(),
        )
        try:
            nested.wait(timeout=15)
        except subprocess.TimeoutExpired:
            nested.kill()
            nested.wait(timeout=10)
            raise

        assert nested_pid_file.exists(), "nested pid never recorded"

        # The outer session's lock must be untouched...
        reason = _lock_reason_for(primary, b)
        assert reason == f"pid {outer_pid}", (
            f"expected the lock to still name the OUTER session pid "
            f"{outer_pid}, got {reason!r} — the nested SessionEnd dropped it"
        )
        # ...and B must still be there: the nested SessionEnd must have
        # exited before ever reaching the unlock / reap-bucket check.
        assert b.exists()
        wt_list = _git(primary, "worktree", "list", "--porcelain").stdout
        assert str(b) in wt_list
    finally:
        outer.terminate()
        try:
            outer.wait(timeout=10)
        except subprocess.TimeoutExpired:
            outer.kill()
            outer.wait(timeout=10)
    _git(primary, "worktree", "unlock", str(b))


def test_session_end_reap_still_reaps_dead_lock(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    """Guards against over-correcting gr256469's fix into a hook that never
    reaps anything: a lock naming an ACTUALLY DEAD pid (the ordinary
    stale-lock case scripts/inflight already flips to dead-lock/safe_remove)
    must still be released, and B still reaped, by a normal (non-nested)
    session-end-reap.sh run.
    """
    primary, b = repo_trio["primary"], repo_trio["b"]
    hook = primary / "scripts" / "hooks" / "session-end-reap.sh"

    dead = subprocess.Popen(["true"], env=_test_env())
    dead.wait(timeout=10)
    dead_pid = dead.pid
    assert _wait_for(lambda: not _pid_alive(dead_pid), timeout=5.0)

    _git(primary, "worktree", "lock", str(b), "--reason", f"pid {dead_pid}")
    assert _lock_reason_for(primary, b) == f"pid {dead_pid}"

    payload = json.dumps({"reason": "logout", "cwd": str(b)})
    result = subprocess.run(
        ["bash", str(hook)],
        cwd=str(primary),
        input=payload,
        env=_test_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr

    assert not b.exists()
    wt_list = _git(primary, "worktree", "list", "--porcelain").stdout
    assert str(b) not in wt_list


def _start_fake_session(
    claude_bin: Path, scratch: Path, cwd: Path, name: str
) -> subprocess.Popen:
    """A durable comm==claude process standing in ``cwd`` that runs no hook —
    a second session started by hand in an already-held tree."""
    script = scratch / f"{name}.sh"
    script.write_text("sleep 60\n", encoding="utf-8")
    return subprocess.Popen(
        [str(claude_bin), str(script)], cwd=str(cwd), env=_test_env()
    )


def _stop(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


def test_session_start_lock_never_steals_a_live_unrelated_lock(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    """gr474985: a second session started in a tree already locked to a live,
    non-ancestor pid must leave that lock alone. The pre-fix hook took it, so
    the second session's SessionEnd later reaped the tree under the first."""
    primary, b = repo_trio["primary"], repo_trio["b"]
    hook = b / "scripts" / "hooks" / "session-start-lock.sh"
    claude_bin = _make_fake_claude_binary(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    first = subprocess.Popen(["sleep", "60"], env=_test_env())
    try:
        _git(primary, "worktree", "lock", str(b), "--reason", f"pid {first.pid}")
        inner = scratch / "second.sh"
        inner.write_text(f'bash "{hook}"\n', encoding="utf-8")
        second = subprocess.Popen(
            [str(claude_bin), str(inner)], cwd=str(b), env=_test_env()
        )
        second.wait(timeout=15)
        assert _lock_reason_for(primary, b) == f"pid {first.pid}"
    finally:
        _stop(first)
    _git(primary, "worktree", "unlock", str(b))


def test_session_end_reap_hands_the_lock_to_a_second_session_in_the_tree(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    """gr474985: the ending session owns the lock and the tree is merged +
    clean, but another live session stands in it. The hook must not remove
    the tree; it relocks it to the survivor so siblings' reapers see it live."""
    primary, b = repo_trio["primary"], repo_trio["b"]
    start_hook = b / "scripts" / "hooks" / "session-start-lock.sh"
    end_hook = b / "scripts" / "hooks" / "session-end-reap.sh"
    claude_bin = _make_fake_claude_binary(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    payload = scratch / "payload.json"
    payload.write_text(
        json.dumps({"reason": "logout", "cwd": str(b)}), encoding="utf-8"
    )
    ending_pid_file = scratch / "ending.pid"

    survivor = _start_fake_session(claude_bin, scratch, b, "survivor")
    try:
        inner = scratch / "ending.sh"
        inner.write_text(
            f"""echo $$ > "{ending_pid_file}"
bash "{start_hook}"
cat "{payload}" | bash "{end_hook}"
""",
            encoding="utf-8",
        )
        ending = subprocess.Popen(
            [str(claude_bin), str(inner)], cwd=str(b), env=_test_env()
        )
        ending.wait(timeout=30)

        assert b.exists()
        assert str(b) in _git(primary, "worktree", "list", "--porcelain").stdout
        assert _lock_reason_for(primary, b) == f"pid {survivor.pid}"
    finally:
        _stop(survivor)
    _git(primary, "worktree", "unlock", str(b))


def test_reap_worktrees_skips_a_dead_locked_tree_with_a_live_session_in_it(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    """gr474985 backstop: the lock-taking session crashed (dead lock), but a
    second session that never got the lock is still in the tree. The sibling
    reaper must skip it and relock to the survivor."""
    primary, b = repo_trio["primary"], repo_trio["b"]
    reap = primary / "scripts" / "reap-worktrees"
    claude_bin = _make_fake_claude_binary(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    dead = subprocess.Popen(["true"], env=_test_env())
    dead.wait(timeout=10)
    _git(primary, "worktree", "lock", str(b), "--reason", f"pid {dead.pid}")

    survivor = _start_fake_session(claude_bin, scratch, b, "survivor")
    try:
        result = subprocess.run(
            ["bash", str(reap)],
            cwd=str(primary),
            env=_reap_env(PRECIS_REAP_GRACE_SECONDS="1"),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.returncode == 0, result.stderr
        assert "gr474985" in result.stdout, result.stdout
        assert b.exists()
        assert _lock_reason_for(primary, b) == f"pid {survivor.pid}"
    finally:
        _stop(survivor)
    _git(primary, "worktree", "unlock", str(b))


def test_session_end_reap_holds_a_lock_owned_by_another_users_live_pid(
    repo_trio: dict[str, Path],
) -> None:
    """The dead-lock path above must not fire on EPERM: a bare `kill -0` fails
    on a live pid this user may not signal, and the hook then unlocked and
    reaped that user's tree. pid 1 is always alive and, outside a root
    container, never ours."""
    primary, b = repo_trio["primary"], repo_trio["b"]
    hook = primary / "scripts" / "hooks" / "session-end-reap.sh"
    _git(primary, "worktree", "lock", str(b), "--reason", "pid 1")

    payload = json.dumps({"reason": "logout", "cwd": str(b)})
    result = subprocess.run(
        ["bash", str(hook)],
        cwd=str(primary),
        input=payload,
        env=_test_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr

    assert b.exists()
    assert _lock_reason_for(primary, b) == "pid 1"
    _git(primary, "worktree", "unlock", str(b))


def test_session_end_reap_holds_when_it_cannot_identify_itself(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    """gr256469, fail-safe direction: the lock names a LIVE pid and
    ``find_session_pid`` cannot resolve this invocation to any session at all
    (no ``claude`` ancestor in the chain — a detached/reparented hook, a ``ps``
    failure, or simply more than 25 hops). "Can't tell whose lock this is"
    must resolve to "don't touch it", never to "unlock anyway".

    The two outcomes are not symmetric, which is what makes this worth a test:
    holding a lock we shouldn't is self-healing (the pid dies, the next run
    reclaims the tree via the dead-lock path above), while releasing one we
    shouldn't is the 1497-file loss. An identity check that bails only on a
    positive mismatch — ``[ -n "$OWN" ] && [ "$OWN" != "$LOCK" ]`` — passes the
    nested test above yet still unlocks and reaps here.
    """
    primary, b = repo_trio["primary"], repo_trio["b"]
    hook = primary / "scripts" / "hooks" / "session-end-reap.sh"

    outer = subprocess.Popen(["sleep", "120"], env=_test_env())
    try:
        outer_pid = outer.pid
        _git(primary, "worktree", "lock", str(b), "--reason", f"pid {outer_pid}")

        # Run the hook straight from the test process: nothing in this
        # ancestry is a `claude`, so find_session_pid yields nothing.
        result = subprocess.run(
            ["bash", str(hook)],
            cwd=str(primary),
            input=json.dumps({"reason": "logout", "cwd": str(b)}),
            env=_test_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.returncode == 0, result.stderr

        assert _lock_reason_for(primary, b) == f"pid {outer_pid}"
        assert b.exists()
    finally:
        outer.kill()
        outer.wait(timeout=10)


def test_session_end_reap_holds_when_shared_lib_is_missing(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    """gr256469, second fail-safe direction. This hook ``cd``s to the PRIMARY
    checkout, so its ``scripts/lib/session-lock.sh`` source resolves THERE —
    not in the worktree the hook shipped from. A worktree running ahead of
    main therefore has the new hook but an old primary with no lib, and the
    ownership guard has no reader for the lock at all.

    With no way to tell a genuinely-unlocked tree from one it merely cannot
    read, the hook must hold. The cost is an un-reaped worktree: visible,
    harmless, and self-correcting the moment the lib reaches the primary.
    """
    primary, b = repo_trio["primary"], repo_trio["b"]
    hook = primary / "scripts" / "hooks" / "session-end-reap.sh"
    lib = primary / "scripts" / "lib" / "session-lock.sh"
    assert lib.exists(), "fixture must stage the lib for its removal to mean anything"
    lib.unlink()

    outer = subprocess.Popen(["sleep", "120"], env=_test_env())
    try:
        outer_pid = outer.pid
        _git(primary, "worktree", "lock", str(b), "--reason", f"pid {outer_pid}")

        result = subprocess.run(
            ["bash", str(hook)],
            cwd=str(primary),
            input=json.dumps({"reason": "logout", "cwd": str(b)}),
            env=_test_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.returncode == 0, result.stderr

        assert _lock_reason_for(primary, b) == f"pid {outer_pid}"
        assert b.exists()
    finally:
        outer.kill()
        outer.wait(timeout=10)


def _reassert(
    lib: Path, worktree: Path, start_pid: int, cwd: Path, **env_extra: str
) -> subprocess.CompletedProcess[str]:
    """Drive ``reassert_session_lock`` straight out of the staged lib.

    ``start_pid`` is handed in explicitly rather than faked up through a
    process tree: ``find_session_pid`` starts its walk AT that pid, so passing
    a live ``comm == claude`` process's own pid resolves on the first hop.
    That keeps these tests about the re-assertion policy (steal / don't steal)
    instead of re-testing the ancestry walk, which the tests above already pin.
    """
    env = _test_env()
    env.update(env_extra)
    return subprocess.run(
        [
            "bash",
            "-c",
            f'source "{lib}"; reassert_session_lock "{worktree}" "{start_pid}"',
        ],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_reassert_session_lock_relocks_a_lockless_shipped_tree(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    """The point of proposal 3 in
    ``docs/backlog/reaper-removed-live-session-worktree.md``: ``scripts/ship``
    leaves a tree clean + merged, which is exactly the ``safe_remove`` shape a
    sibling session's reaper deletes. If the lock has gone missing while the
    session is still alive, ship must put it back.

    The fixture's B is already in that post-ship state, so asserting the
    bucket flips away from ``safe_remove`` is what makes this a test of the
    actual exposure rather than of the lock string alone.
    """
    primary, b = repo_trio["primary"], repo_trio["b"]
    lib = primary / "scripts" / "lib" / "session-lock.sh"
    claude_bin = _make_fake_claude_binary(tmp_path)

    assert _lock_reason_for(primary, b) is None
    before = _bucket_for(
        _run([str(primary / "scripts" / "inflight"), "--json"], primary).stdout, b
    )
    assert before["bucket"] == "safe_remove", (
        "fixture must start in the exposed state for this test to mean anything"
    )

    session = subprocess.Popen(
        [str(claude_bin), "-c", "sleep 120; true"], env=_test_env()
    )
    try:
        result = _reassert(lib, b, session.pid, cwd=primary)
        assert result.returncode == 0, result.stderr
        assert result.stdout == str(session.pid), result.stderr

        assert _lock_reason_for(primary, b) == f"pid {session.pid}"
        after = _bucket_for(
            _run([str(primary / "scripts" / "inflight"), "--json"], primary).stdout, b
        )
        assert after["bucket"] != "safe_remove"
    finally:
        session.kill()
        session.wait(timeout=10)


def test_reassert_session_lock_never_steals_a_live_lock(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    """A lock naming a pid that is alive right now is left strictly alone — it
    is either this session's already (nothing to do) or an unrelated
    session's, and moving one out from under a live session is the failure
    mode this whole file exists to prevent. Same asymmetry as the hooks: a
    stale lock self-heals, a stolen one loses work.
    """
    primary, b = repo_trio["primary"], repo_trio["b"]
    lib = primary / "scripts" / "lib" / "session-lock.sh"
    claude_bin = _make_fake_claude_binary(tmp_path)

    holder = subprocess.Popen(["sleep", "120"], env=_test_env())
    session = subprocess.Popen(
        [str(claude_bin), "-c", "sleep 120; true"], env=_test_env()
    )
    try:
        _git(primary, "worktree", "lock", str(b), "--reason", f"pid {holder.pid}")

        result = _reassert(lib, b, session.pid, cwd=primary)
        assert result.returncode == 0, result.stderr
        assert result.stdout == "", "must not report having taken a lock it left alone"
        assert _lock_reason_for(primary, b) == f"pid {holder.pid}"
    finally:
        for proc in (holder, session):
            proc.kill()
            proc.wait(timeout=10)


def test_reassert_session_lock_reclaims_a_dead_lock(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    """The mirror of the test above, and the reason it can't simply bail on
    "a lock exists": the state that actually shows up in practice is a lock
    naming a pid that has since died (a nested ``claude -p`` that exited, a
    killed background task). That is not a live claim on the tree, so ship
    reclaims it.
    """
    primary, b = repo_trio["primary"], repo_trio["b"]
    lib = primary / "scripts" / "lib" / "session-lock.sh"
    claude_bin = _make_fake_claude_binary(tmp_path)

    dead = subprocess.Popen(["true"], env=_test_env())
    dead.wait(timeout=10)
    assert _wait_for(lambda: not _pid_alive(dead.pid), timeout=5.0)
    _git(primary, "worktree", "lock", str(b), "--reason", f"pid {dead.pid}")

    session = subprocess.Popen(
        [str(claude_bin), "-c", "sleep 120; true"], env=_test_env()
    )
    try:
        result = _reassert(lib, b, session.pid, cwd=primary)
        assert result.returncode == 0, result.stderr
        assert _lock_reason_for(primary, b) == f"pid {session.pid}"
    finally:
        session.kill()
        session.wait(timeout=10)


def test_reassert_session_lock_honours_the_no_autoreap_escape_hatch(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    """``PRECIS_NO_AUTOREAP=1`` turns off the whole reap apparatus, so there is
    nothing for a lock to protect against — all three reapers no-op on it and
    this must too, or a nested ``claude -p`` running a ship would start
    writing locks the reapers have been told to ignore.
    """
    primary, b = repo_trio["primary"], repo_trio["b"]
    lib = primary / "scripts" / "lib" / "session-lock.sh"
    claude_bin = _make_fake_claude_binary(tmp_path)

    session = subprocess.Popen(
        [str(claude_bin), "-c", "sleep 120; true"], env=_test_env()
    )
    try:
        result = _reassert(lib, b, session.pid, cwd=primary, PRECIS_NO_AUTOREAP="1")
        assert result.returncode == 0, result.stderr
        assert _lock_reason_for(primary, b) is None
    finally:
        session.kill()
        session.wait(timeout=10)


def test_reassert_session_lock_noops_on_the_primary_checkout(
    repo_trio: dict[str, Path],
    tmp_path: Path,
) -> None:
    """Only trees under ``.claude/worktrees/`` are ever locked — the primary
    checkout is never reaped and ``session-start-lock.sh`` skips it too. ship
    runs from the primary whenever a repo isn't using worktrees at all, so
    this path is reachable and must stay quiet rather than locking it.
    """
    primary = repo_trio["primary"]
    lib = primary / "scripts" / "lib" / "session-lock.sh"
    claude_bin = _make_fake_claude_binary(tmp_path)

    session = subprocess.Popen(
        [str(claude_bin), "-c", "sleep 120; true"], env=_test_env()
    )
    try:
        result = _reassert(lib, primary, session.pid, cwd=primary)
        assert result.returncode == 0, result.stderr
        assert result.stdout == ""
        assert _lock_reason_for(primary, primary) is None
    finally:
        session.kill()
        session.wait(timeout=10)


@pytest.fixture
def guard_repo(tmp_path: Path) -> dict[str, Path]:
    """A throwaway repo with the same post-ship 'merged + clean' shape for
    worktree B as ``repo_trio``, but with a ``.gitignore`` for ``.claude/*``
    (mirroring THIS repo's own — see the module docstring) and only the two
    scripts these tests actually exercise (``inflight``, ``reap-worktrees`` —
    no hooks/lock lib, since none of the gr260192 guards touch locking).
    Kept separate from ``repo_trio`` rather than risking a change to a
    fixture several other tests in this module already pin the exact shape
    of.
    """
    primary = tmp_path / "primary"
    primary.mkdir()
    _git(primary, "init", "-q", "-b", "main")

    scripts_dir = primary / "scripts"
    scripts_dir.mkdir()
    hooks_dir = scripts_dir / "hooks"
    hooks_dir.mkdir()
    shutil.copy2(INFLIGHT_SRC, scripts_dir / "inflight")
    shutil.copy2(REAP_SRC, scripts_dir / "reap-worktrees")
    (scripts_dir / "lib").mkdir(exist_ok=True)
    for name in ("git-network.sh", "git_network.py"):
        shutil.copy2(REPO_ROOT / "scripts/lib" / name, scripts_dir / "lib" / name)
    shutil.copy2(SUBAGENT_TASK_STATE_SRC, hooks_dir / "subagent-task-state.py")
    (scripts_dir / "inflight").chmod(0o755)
    (scripts_dir / "reap-worktrees").chmod(0o755)

    (primary / ".gitignore").write_text(".claude/*\n", encoding="utf-8")
    (primary / "README.md").write_text("root\n", encoding="utf-8")
    _git(primary, "add", "-A")
    _git(primary, "commit", "-q", "-m", "initial")

    b = primary / ".claude" / "worktrees" / "B"
    _git(primary, "worktree", "add", "-q", "-b", "worktree-B", str(b), "main")

    # Real work, squash-merged into main, then B reset onto shipped main —
    # merged + clean, the safe_remove trigger shape (see repo_trio).
    (b / "feature.txt").write_text("feature work\n", encoding="utf-8")
    _git(b, "add", "-A")
    _git(b, "commit", "-q", "-m", "feature work")
    _git(primary, "merge", "-q", "--squash", "worktree-B")
    _git(primary, "commit", "-q", "-m", "feature work (squashed)")
    _git(b, "reset", "-q", "--hard", "main")

    return {"primary": primary, "b": b}


def _reap_env(**overrides: str) -> dict[str, str]:
    env = _test_env()
    env.update(overrides)
    return env


def _subagent_event(
    tree: Path,
    event: str,
    agent_id: str,
    cwd: Path | None = None,
    payload: dict[str, str] | None = None,
) -> None:
    """Fire the real SubagentStart/SubagentStop hook with its project dir set
    to <tree> — the PARENT session's tree, which is all the hook's command
    line can ever name. <cwd> is the payload's `cwd` field, what the harness
    reports as the agent's own tree for a worktree-isolated subagent
    (gr513859); <payload> overrides the whole stdin object when a test needs
    the real wire shape. Run as a plain subprocess, so no `claude` ancestor
    exists and the marker carries no pid (the no-pid path is exercised too)."""
    script = tree / "scripts" / "hooks" / "subagent-task-state.py"
    if payload is None:
        payload = {"agent_id": agent_id}
        if cwd is not None:
            payload["cwd"] = str(cwd)
    result = run_uv_script(
        script,
        event,
        str(tree),
        cwd=str(tree),
        env={**_test_env(), "CLAUDE_PROJECT_DIR": str(tree)},
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr


def _task_state_dir(primary: Path) -> Path:
    return primary / ".git" / "precis-agent-tasks"


def _write_marker(primary: Path, payload: dict) -> Path:
    state = _task_state_dir(primary)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = state / f"{payload['agent_id']}.json"
    marker.write_text(json.dumps(payload), encoding="utf-8")
    return marker


def _check_task(primary: Path, path: Path, repo: Path | None = None) -> tuple[int, str]:
    """Run the staged helper's `check` verb against <path> (with <repo> as
    the fallback repo context when given): (rc, stdout)."""
    script = primary / "scripts" / "hooks" / "subagent-task-state.py"
    cmd = ["python3", str(script), "check", str(path)]
    if repo is not None:
        cmd.append(str(repo))
    result = subprocess.run(
        cmd,
        cwd=str(primary),
        env=_test_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.returncode, result.stdout.strip()


def _utc_now_z() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _spawn_task_session(
    primary: Path, agent_id: str, tree: Path, claude_bin: Path, tmp_path: Path
) -> subprocess.Popen:
    """A live fake `claude` session (real binary, comm == "claude") that runs
    the real `start` hook for <agent_id> with <tree> as the project dir, then
    stays alive — so the marker records its pid and `pid <that pid>` locks
    can stand in for the harness's own agent-tree lock."""
    hook = primary / "scripts" / "hooks" / "subagent-task-state.py"
    inner = tmp_path / f"task-session-{agent_id}.sh"
    inner.write_text(
        f"printf '%s' '{json.dumps({'agent_id': agent_id})}' "
        f'| "{hook}" start "{tree}"\nsleep 300\n',
        encoding="utf-8",
    )
    proc = subprocess.Popen([str(claude_bin), str(inner)], env=_test_env())
    marker = _task_state_dir(primary) / f"{agent_id}.json"

    def _marker_has_pid() -> bool:
        try:
            return json.loads(marker.read_text(encoding="utf-8")).get("pid") == proc.pid
        except (OSError, json.JSONDecodeError):
            return False

    assert _wait_for(_marker_has_pid), (
        f"marker for {agent_id} never recorded the fake session pid {proc.pid}"
    )
    return proc


def test_subagent_lifecycle_hooks_track_task_ids() -> None:
    settings = json.loads(
        (REPO_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    for event, action in (("SubagentStart", "start"), ("SubagentStop", "stop")):
        commands = [
            hook["command"]
            for group in settings["hooks"][event]
            for hook in group["hooks"]
        ]
        assert any(
            "subagent-task-state.py" in command and f" {action} " in command
            for command in commands
        )


def test_subagent_task_marks_only_its_own_tree(
    guard_repo: dict[str, Path],
) -> None:
    """gr513174 cause 1: a marker written by a session in the primary must
    mark ONLY the primary — the whole-repo read it used to get is what froze
    the reaper on every tree. B (merged + clean, unrelated) stays
    safe_remove and reaps while the task is live."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    reap = primary / "scripts" / "reap-worktrees"
    inflight = primary / "scripts" / "inflight"
    _subagent_event(primary, "start", "task-live-123")
    try:
        out = _run([str(inflight), "--json"], primary).stdout
        row = _bucket_for(out, primary)
        assert row["session"] == "live-task#task-live-123", row
        row_b = _bucket_for(out, b)
        assert row_b["bucket"] == "safe_remove", row_b
        assert row_b["session"] == "—", row_b

        result = subprocess.run(
            ["bash", str(reap)],
            cwd=str(primary),
            env=_reap_env(PRECIS_REAP_GRACE_SECONDS="0"),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.returncode == 0, result.stderr
        assert not b.exists()
    finally:
        _subagent_event(primary, "stop", "task-live-123")


def test_subagent_task_in_tree_blocks_that_tree(
    guard_repo: dict[str, Path],
) -> None:
    """The scoped check must still protect the tree the task actually runs
    in: a marker whose cwd is B keeps B live_subagent and off the reaper."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    reap = primary / "scripts" / "reap-worktrees"
    inflight = primary / "scripts" / "inflight"
    _subagent_event(b, "start", "task-b-1")
    try:
        row = _bucket_for(_run([str(inflight), "--json"], primary).stdout, b)
        assert row["bucket"] == "live_subagent", row
        assert row["session"] == "live-task#task-b-1", row

        result = subprocess.run(
            ["bash", str(reap)],
            cwd=str(primary),
            env=_reap_env(PRECIS_REAP_GRACE_SECONDS="0"),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.returncode == 0, result.stderr
        assert b.exists()
    finally:
        _subagent_event(b, "stop", "task-b-1")


def test_stale_markers_are_ignored_and_unlinked(
    guard_repo: dict[str, Path],
) -> None:
    """Markers that cannot describe a live task — a dead recorded pid, an
    age past the helper's bound, the old {"agent_id"}-only shape, and a
    corrupt file — are ignored on read AND removed, so they cannot freeze
    the reaper again (gr513174)."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    dead = subprocess.Popen(["sleep", "60"])
    dead.terminate()
    dead.wait(timeout=10)
    aged = (
        (datetime.now(UTC) - timedelta(hours=7))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )
    markers = [
        _write_marker(
            primary,
            {
                "agent_id": "task-dead",
                "cwd": str(b.resolve()),
                "pid": dead.pid,
                "started_at": _utc_now_z(),
            },
        ),
        _write_marker(
            primary,
            {
                "agent_id": "task-aged",
                "cwd": str(b.resolve()),
                "pid": os.getpid(),
                "started_at": aged,
            },
        ),
        _write_marker(primary, {"agent_id": "task-legacy"}),
    ]
    corrupt = _task_state_dir(primary) / "task-corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    markers.append(corrupt)

    rc, out = _check_task(primary, b)
    assert (rc, out) == (1, "")
    for marker in markers:
        assert not marker.exists(), marker

    row = _bucket_for(
        _run([str(primary / "scripts" / "inflight"), "--json"], primary).stdout, b
    )
    assert row["bucket"] == "safe_remove", row


def test_marker_records_session_pid_tree_and_start(
    repo_trio: dict[str, Path], tmp_path: Path
) -> None:
    """The `start` hook run under a real `claude`-named session records the
    durable session pid (not the transient wrapper's), the project dir it was
    invoked with, and a Z-suffixed UTC timestamp — the fields scoping needs."""
    primary, b, a = repo_trio["primary"], repo_trio["b"], repo_trio["a"]
    claude_bin = _make_fake_claude_binary(tmp_path)
    session = _spawn_task_session(primary, "task-fields", b, claude_bin, tmp_path)
    try:
        marker = _task_state_dir(primary) / "task-fields.json"
        data = json.loads(marker.read_text(encoding="utf-8"))
        assert data["pid"] == session.pid, data
        assert data["cwd"] == str(b.resolve()), data
        datetime.fromisoformat(data["started_at"].replace("Z", "+00:00"))

        assert _check_task(primary, b) == (0, "task-fields")
        assert _check_task(primary, a) == (1, "")
    finally:
        session.terminate()
        session.wait(timeout=10)
        _subagent_event(b, "stop", "task-fields")


def test_marker_scopes_to_agent_tree_from_payload_cwd(
    repo_trio: dict[str, Path],
) -> None:
    """gr513859: the SubagentStart hook fires in the PARENT's tree, but the
    marker must scope to the agent's own worktree — here via the payload's
    `cwd` — so `check` is busy for that tree and clear everywhere else."""
    primary, b, a = repo_trio["primary"], repo_trio["b"], repo_trio["a"]
    _subagent_event(primary, "start", "task-own-tree", cwd=a)
    try:
        marker = json.loads(
            (_task_state_dir(primary) / "task-own-tree.json").read_text(
                encoding="utf-8"
            )
        )
        assert marker["cwd"] == str(a.resolve()), marker
        assert _check_task(primary, a) == (0, "task-own-tree")
        assert _check_task(primary, primary) == (1, "")
        assert _check_task(primary, b) == (1, "")
    finally:
        _subagent_event(primary, "stop", "task-own-tree")


def test_marker_scopes_to_worktree_locked_for_the_agent_id(
    repo_trio: dict[str, Path],
) -> None:
    """gr513859: with no `cwd` in the payload, the tree the harness locked
    for the agent id ("claude agent <id> (pid <N>)") is the marker's cwd —
    this is how a worktree-isolated task is found on a harness whose
    SubagentStart payload only carries the parent's cwd."""
    primary, b, a = repo_trio["primary"], repo_trio["b"], repo_trio["a"]
    _git(
        primary,
        "worktree",
        "lock",
        str(a),
        "--reason",
        "claude agent task-locked (pid 424242)",
    )
    try:
        _subagent_event(primary, "start", "task-locked")
        marker = json.loads(
            (_task_state_dir(primary) / "task-locked.json").read_text(encoding="utf-8")
        )
        assert marker["cwd"] == str(a.resolve()), marker
        assert _check_task(primary, a) == (0, "task-locked")
        assert _check_task(primary, primary) == (1, "")
        assert _check_task(primary, b) == (1, "")
    finally:
        _subagent_event(primary, "stop", "task-locked")
        _git(primary, "worktree", "unlock", str(a))


def test_check_answers_for_a_removed_worktree(
    repo_trio: dict[str, Path], tmp_path: Path
) -> None:
    """gr513859: the reaper asks `check` about trees that are already GONE —
    `git -C` refuses a missing directory, so the helper walks up to a
    surviving ancestor (still the same repo), and falls back to the repo
    context the caller passes for a path with no repo anywhere. A marker
    naming a deleted tree keeps protecting its leftover containers."""
    primary = repo_trio["primary"]
    gone = primary / ".claude" / "worktrees" / "gone-tree"
    _subagent_event(primary, "start", "task-gone", cwd=gone)
    try:
        assert _check_task(primary, gone) == (0, "task-gone")
        assert _check_task(primary, gone, repo=primary) == (0, "task-gone")
    finally:
        _subagent_event(primary, "stop", "task-gone")

    # A path with no repo in its ancestry can't be probed at all: the
    # caller's repo context decides — fail closed without it, judged
    # against the repo's own markers with it.
    foreign = tmp_path / "elsewhere" / "gone-tree"
    _write_marker(
        primary,
        {
            "agent_id": "task-foreign",
            "cwd": str(foreign),
            "started_at": _utc_now_z(),
        },
    )
    assert _check_task(primary, foreign) == (2, "")
    assert _check_task(primary, foreign, repo=primary) == (0, "task-foreign")
    assert _check_task(primary, tmp_path / "elsewhere" / "other", repo=primary) == (
        1,
        "",
    )


def test_take_agent_refuses_a_live_subagent_task(
    repo_trio: dict[str, Path], tmp_path: Path
) -> None:
    """A worktree-isolated agent tree never has the marker's cwd (the
    SubagentStart hook fires in the PARENT session's tree); it is covered by
    the lock its parent session's pid holds on it — the `pid <N>` shape the
    harness itself writes."""
    primary, caller = repo_trio["primary"], repo_trio["a"]
    agent = primary / ".claude" / "worktrees" / "agent-a1b2c3"
    _git(
        primary,
        "worktree",
        "add",
        "-q",
        "-b",
        "worktree-agent-a1b2c3",
        str(agent),
        "main",
    )
    claude_bin = _make_fake_claude_binary(tmp_path)
    session = _spawn_task_session(
        primary, "task-live-take", primary, claude_bin, tmp_path
    )
    try:
        _git(
            primary,
            "worktree",
            "lock",
            str(agent),
            "--reason",
            f"claude agent a1b2c3 (pid {session.pid})",
        )
        result = subprocess.run(
            ["bash", str(TAKE_AGENT_SRC), "--discard", "agent-a1b2c3"],
            cwd=str(caller),
            env=_test_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.returncode != 0
        assert "active subagent task task-live-take" in result.stderr
        assert agent.exists()
    finally:
        session.terminate()
        session.wait(timeout=10)
        _subagent_event(primary, "stop", "task-live-take")
        _git(primary, "worktree", "unlock", str(agent))


def test_check_plain_pid_lock_never_scopes_a_marker(
    guard_repo: dict[str, Path], alive_pid: int
) -> None:
    """gr573220: a marker whose pid happens to equal the pid in a tree's
    plain ``pid <N>`` session lock is NOT that tree's task — a builder
    tree handed to the coordinator keeps exactly such a lock (naming the
    coordinator's session pid), which would otherwise match every marker
    the coordinator session writes and freeze the tree on any live
    subagent. Only the harness agent lock ("claude agent <id> (pid N)")
    may scope by pid."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    _git(primary, "worktree", "lock", str(b), "--reason", f"pid {alive_pid}")
    _write_marker(
        primary,
        {
            "agent_id": "task-elsewhere",
            "cwd": str(primary.resolve()),
            "pid": alive_pid,
            "started_at": _utc_now_z(),
        },
    )
    try:
        # The marker is live and scopes to ITS tree (primary)…
        assert _check_task(primary, primary) == (0, "task-elsewhere")
        # …never to the plain-pid-locked B — check and inflight agree.
        assert _check_task(primary, b) == (1, "")
        row = _bucket_for(
            _run([str(primary / "scripts" / "inflight"), "--json"], primary).stdout,
            b,
        )
        assert row["session"] == f"live#{alive_pid}", row
    finally:
        _git(primary, "worktree", "unlock", str(b))


def test_check_marker_in_tree_survives_an_unrelated_pid_lock(
    guard_repo: dict[str, Path], alive_pid: int
) -> None:
    """The cwd clause is untouched: a marker whose cwd IS the locked tree
    still marks it live, whatever ``pid <N>`` the lock reason carries."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    _git(primary, "worktree", "lock", str(b), "--reason", f"pid {alive_pid}")
    _write_marker(
        primary,
        {
            "agent_id": "task-in-b",
            "cwd": str(b.resolve()),
            "pid": os.getpid(),
            "started_at": _utc_now_z(),
        },
    )
    try:
        assert _check_task(primary, b) == (0, "task-in-b")
        row = _bucket_for(
            _run([str(primary / "scripts" / "inflight"), "--json"], primary).stdout,
            b,
        )
        assert row["session"] == "live-task#task-in-b", row
    finally:
        _git(primary, "worktree", "unlock", str(b))


def test_check_agent_lock_pid_scopes_the_isolated_child(
    guard_repo: dict[str, Path], alive_pid: int
) -> None:
    """The lock-pid clause's only legitimate user: a worktree-isolated
    agent child locked ``claude agent <id> (pid <N>)`` — the harness
    records the PARENT session's pid there, and that session's markers
    (cwd: the parent tree) still scope to the agent's tree."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    agent = primary / ".claude" / "worktrees" / "agent-a1b2c3"
    _git(
        primary,
        "worktree",
        "add",
        "-q",
        "-b",
        "worktree-agent-a1b2c3",
        str(agent),
        "main",
    )
    _git(
        primary,
        "worktree",
        "lock",
        str(agent),
        "--reason",
        f"claude agent a1b2c3 (pid {alive_pid})",
    )
    _write_marker(
        primary,
        {
            "agent_id": "task-isolated",
            "cwd": str(primary.resolve()),
            "pid": alive_pid,
            "started_at": _utc_now_z(),
        },
    )
    try:
        assert _check_task(primary, agent) == (0, "task-isolated")
        assert _check_task(primary, b) == (1, "")
        row = _bucket_for(
            _run([str(primary / "scripts" / "inflight"), "--json"], primary).stdout,
            agent,
        )
        assert row["session"] == "live-task#task-isolated", row
    finally:
        _git(primary, "worktree", "unlock", str(agent))


def test_untracked_agent_tree_needs_judgment(
    guard_repo: dict[str, Path],
) -> None:
    primary, b = guard_repo["primary"], guard_repo["b"]
    agent = primary / ".claude" / "worktrees" / "agent-a1b2c3"
    _git(
        primary,
        "worktree",
        "add",
        "-q",
        "-b",
        "worktree-agent-a1b2c3",
        str(agent),
        "main",
    )
    (b / "preserve.txt").write_text("keep the control tree\n", encoding="utf-8")

    row = _bucket_for(
        _run([str(primary / "scripts" / "inflight"), "--json"], primary).stdout,
        agent,
    )
    assert row["bucket"] == "needs_judgment", row

    result = subprocess.run(
        ["bash", str(primary / "scripts" / "reap-worktrees")],
        cwd=str(primary),
        env=_reap_env(PRECIS_REAP_GRACE_SECONDS="0"),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert agent.exists()


def test_reap_worktrees_purpose_tripwire_blocks_removal(
    guard_repo: dict[str, Path],
) -> None:
    """docs/backlog/reaper-removed-live-session-worktree.md proposal 2: a
    FRESH ``.claude/purpose`` file in an otherwise safe_remove tree (merged +
    clean, per the fixture) demotes it to not-removed even though nothing
    else about the bucket changed — the false positive the tripwire exists
    to catch: a session that just wrote its purpose and is mid-turn in a
    tree that momentarily looks removable.
    """
    primary, b = guard_repo["primary"], guard_repo["b"]
    reap = primary / "scripts" / "reap-worktrees"
    inflight = primary / "scripts" / "inflight"

    before = _bucket_for(_run([str(inflight), "--json"], primary).stdout, b)
    assert before["bucket"] == "safe_remove", (
        "fixture must start safe_remove for this test to mean anything"
    )

    purpose_dir = b / ".claude"
    purpose_dir.mkdir(parents=True, exist_ok=True)
    (purpose_dir / "purpose").write_text("mid-task work\n", encoding="utf-8")

    result = subprocess.run(
        ["bash", str(reap)],
        cwd=str(primary),
        env=_reap_env(PRECIS_REAP_GRACE_SECONDS="1"),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert "purpose" in result.stdout.lower(), result.stdout

    assert b.exists()
    wt_list = _git(primary, "worktree", "list", "--porcelain").stdout
    assert str(b) in wt_list


def test_reap_worktrees_purpose_tripwire_respects_staleness_threshold(
    guard_repo: dict[str, Path],
) -> None:
    """The tripwire is a THRESHOLD, not "any purpose file ever blocks reap
    forever": an old purpose file (mtime older than
    PRECIS_REAP_PURPOSE_FRESH_SECONDS) must not shield a genuinely-abandoned,
    merged+clean tree from the normal safe_remove path — otherwise a stale
    purpose left over from a long-finished task would leak worktrees forever.
    """
    primary, b = guard_repo["primary"], guard_repo["b"]
    reap = primary / "scripts" / "reap-worktrees"

    purpose_dir = b / ".claude"
    purpose_dir.mkdir(parents=True, exist_ok=True)
    purpose_file = purpose_dir / "purpose"
    purpose_file.write_text("old task, long done\n", encoding="utf-8")
    old = time.time() - 3600
    os.utime(purpose_file, (old, old))

    result = subprocess.run(
        ["bash", str(reap)],
        cwd=str(primary),
        env=_reap_env(
            PRECIS_REAP_GRACE_SECONDS="1",
            PRECIS_REAP_PURPOSE_FRESH_SECONDS="60",
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr

    assert not b.exists()
    wt_list = _git(primary, "worktree", "list", "--porcelain").stdout
    assert str(b) not in wt_list


def test_reap_worktrees_grace_period_skips_a_tree_that_goes_dirty_mid_sleep(
    guard_repo: dict[str, Path],
) -> None:
    """docs/backlog/reaper-liveness-race.md / proposal 1: the bucket is
    re-verified a SECOND time, right before removal, after a grace-period
    sleep — not just once up front. A tree that was safe_remove at the start
    of the sleep but picks up untracked work during it (a session resuming
    mid-turn) must survive.
    """
    primary, b = guard_repo["primary"], guard_repo["b"]
    reap = primary / "scripts" / "reap-worktrees"

    proc = subprocess.Popen(
        ["bash", str(reap)],
        cwd=str(primary),
        env=_reap_env(PRECIS_REAP_GRACE_SECONDS="3"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        # Land the edit INSIDE the grace window, not at a guessed offset:
        # the reaper's only child during the shared sleep is `sleep`, so
        # its appearance proves the first bucket pass already ran AND B
        # was a candidate. A fixed delay races that pass — on a loaded
        # host the first scan can outlast it, B is "keep" before grace
        # even starts, and the run reports "nothing to reap" (gr514910).
        assert _wait_for(
            lambda: (
                subprocess.run(
                    ["pgrep", "-P", str(proc.pid), "sleep"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                ).stdout.strip()
                != ""
            ),
            timeout=15.0,
        ), "reaper never reached its grace sleep — B wasn't a candidate?"
        assert b.exists(), "worktree removed before the grace sleep even elapsed"
        (b / "resumed-work.txt").write_text("mid-turn edit\n", encoding="utf-8")

        stdout, stderr = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    assert proc.returncode == 0, stderr
    assert "skip" in stdout.lower(), stdout

    assert b.exists()
    wt_list = _git(primary, "worktree", "list", "--porcelain").stdout
    assert str(b) in wt_list


def test_reap_worktrees_grace_period_still_reaps_when_nothing_changes(
    guard_repo: dict[str, Path],
) -> None:
    """Guards against over-correcting proposal 1 into a reaper that never
    removes anything: a tree that is STILL safe_remove after the grace sleep
    (nothing changed) must be reaped normally, same as before the hardening.
    """
    primary, b = guard_repo["primary"], guard_repo["b"]
    reap = primary / "scripts" / "reap-worktrees"

    result = subprocess.run(
        ["bash", str(reap)],
        cwd=str(primary),
        env=_reap_env(PRECIS_REAP_GRACE_SECONDS="1"),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr

    assert not b.exists()
    wt_list = _git(primary, "worktree", "list", "--porcelain").stdout
    assert str(b) not in wt_list


# The real SubagentStart wire shape, captured from a live session's hook
# run (gr514913): field set verbatim, values scrubbed. A worktree-isolated
# task's payload `cwd` names its own `agent-<agent_id>` worktree; a
# non-isolated task's carries the parent's cwd — both confirmed against
# <git-common>/precis-agent-tasks/payloads.jsonl.
_REAL_SUBAGENT_START_PAYLOAD = {
    "session_id": "00000000-0000-4000-8000-000000000000",
    "transcript_path": "/tmp/scrubbed-project/session.jsonl",
    "prompt_id": "11111111-1111-4111-8111-111111111111",
    "agent_id": "a1b2c3d4e5f6a7b8c",
    "agent_type": "general-purpose",
    "hook_event_name": "SubagentStart",
}


def test_subagent_hook_parses_the_real_payload_shape(
    guard_repo: dict[str, Path],
) -> None:
    """gr514913: feed the hook the real SubagentStart payload (the field set
    a live run emits, scrubbed — _REAL_SUBAGENT_START_PAYLOAD). The isolated
    task's `cwd` names its own `agent-<agent_id>` tree, so the marker scopes
    there, not to the hook's project dir (the parent's tree)."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    agent_id = _REAL_SUBAGENT_START_PAYLOAD["agent_id"]
    agent = primary / ".claude" / "worktrees" / f"agent-{agent_id}"
    payload = {**_REAL_SUBAGENT_START_PAYLOAD, "cwd": str(agent)}
    _subagent_event(primary, "start", agent_id, payload=payload)
    try:
        marker = json.loads(
            (_task_state_dir(primary) / f"{agent_id}.json").read_text(encoding="utf-8")
        )
        assert marker["agent_id"] == agent_id, marker
        assert marker["cwd"] == str(agent.resolve()), marker
        assert _check_task(primary, agent) == (0, agent_id)
        assert _check_task(primary, primary) == (1, "")
        assert _check_task(primary, b) == (1, "")

        rec = json.loads(
            (_task_state_dir(primary) / "payloads.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()[-1]
        )
        assert rec["action"] == "start"
        assert rec["payload"] == payload
    finally:
        _subagent_event(primary, "stop", agent_id)


def test_subagent_hook_logs_raw_payload(guard_repo: dict[str, Path]) -> None:
    """gr513893: every SubagentStart payload lands raw in
    precis-agent-tasks/payloads.jsonl — the empirical evidence channel for
    what `cwd` a worktree-isolated agent actually carries."""
    primary = guard_repo["primary"]
    _subagent_event(primary, "start", "payloadagent1", cwd=primary)
    lines = (
        (_task_state_dir(primary) / "payloads.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    rec = json.loads(lines[-1])
    assert rec["action"] == "start"
    assert rec["payload"]["agent_id"] == "payloadagent1"
    assert rec["payload"]["cwd"] == str(primary)
    assert rec["at"].endswith("Z")


def test_reap_worktrees_archives_gitignored_scratch_and_dotclaude(
    guard_repo: dict[str, Path], tmp_path: Path
) -> None:
    """gr514254: a dogfood tree's gitignored scratch/ (repro fixtures) and
    .claude/ (handoffs, ship logs) used to die with the worktree. The reaper
    must archive both to PRECIS_REAPED_SCRATCH_DIR/<tree>/<dir> before
    ``git worktree remove``."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    archive_root = tmp_path / "reaped-scratch"
    # scratch/ must be ignored WITHOUT dirtying B (an ignored-file check is
    # against B's own checkout, and an uncommitted .gitignore would itself
    # make it dirty). The shared .git/info/exclude covers every worktree —
    # same effect as the real repo's committed .gitignore. (.claude/* is
    # already ignored by the fixture's committed .gitignore.)
    exclude = primary / ".git" / "info" / "exclude"
    exclude.write_text(
        exclude.read_text(encoding="utf-8") + "scratch/\n", encoding="utf-8"
    )
    payload = b / "scratch" / "unicycle"
    payload.mkdir(parents=True)
    (payload / "main.py").write_text("# the fixture\n", encoding="utf-8")
    (b / ".claude").mkdir()
    (b / ".claude" / "handoff.md").write_text("left: a note\n", encoding="utf-8")

    reap = primary / "scripts" / "reap-worktrees"
    result = subprocess.run(
        ["bash", str(reap)],
        cwd=str(primary),
        env=_reap_env(
            PRECIS_REAP_GRACE_SECONDS="1",
            PRECIS_REAPED_SCRATCH_DIR=str(archive_root),
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert not b.exists()
    saved = archive_root / "B" / "scratch" / "unicycle" / "main.py"
    assert saved.read_text(encoding="utf-8") == "# the fixture\n"
    saved_claude = archive_root / "B" / ".claude" / "handoff.md"
    assert saved_claude.read_text(encoding="utf-8") == "left: a note\n"
    assert "archived B/scratch" in result.stdout
    assert "archived B/.claude" in result.stdout


def test_ship_wires_the_lock_re_assertion_at_both_windows() -> None:
    """The lib function is inert unless ``scripts/ship`` actually calls it, and
    a shell script draws no coverage signal from the gate — so pin the wiring
    directly. Two calls, deliberately: one up front (repairing a lock already
    lost before this run, so the exposure never spans the whole gate) and one
    after the branch reset, which is the moment the tree becomes clean +
    merged and therefore removable.
    """
    ship = (REPO_ROOT / "scripts" / "ship").read_text(encoding="utf-8")
    assert "scripts/lib/session-lock.sh" in ship, "ship must source the shared lib"
    # Call sites, at any indent (the --release path nests the post-land one).
    calls = [ln for ln in ship.splitlines() if ln.strip() == "_relock"]
    assert len(calls) == 4, (
        "expected four _relock call sites in scripts/ship (pre-gate repair, "
        "post-reset window, and the --release and --onto post-landing windows)"
    )
    for fn in ("_release_after_landing() {", "_onto_after_landing() {"):
        body = ship[ship.index(fn) :]
        assert body[: body.index("\n}\n")].count("_relock") == 1, fn


# --- gr331378: scripts/inflight's squash-absorbed content-equality fallback ---
#
# `git cherry`'s per-commit patch-id matching only ever recognises a commit as
# merged if SOME commit reachable from $BASE carries an equivalent patch. A
# worktree with several local commits whose CUMULATIVE diff was squash-merged
# into main as one commit never satisfies that per-commit test -- none of the
# individual commits' patch-ids match the one squash commit -- so it stays
# `has_unmerged_work` forever, and nothing ever reaps it (this is the leak
# gr331378 traces the leaked precis-test-* networks back to). The three tests
# below build the exact multi-commit-then-squash-merge shape directly (no
# `repo_trio` -- that fixture's B is a SINGLE commit, already handled by the
# pre-existing `git cherry` path, and it also resets B onto main afterwards,
# which would mask the very gap being tested).


def test_inflight_buckets_squash_absorbed_multi_commit_branch_safe_remove(
    tmp_path: Path,
) -> None:
    """The positive case live-verified before this fix shipped: B carries TWO
    real commits, both squash-merged into main as a single commit, and B's
    own branch is never reset (the trigger state -- see module docstring
    above). `git cherry` alone reports both commits unmerged; the
    `merge-tree --write-tree` content-equality fallback must recognise the
    branch is fully absorbed anyway and flip the verdict/bucket to
    `in-main` / `safe_remove`.
    """
    primary = tmp_path / "primary"
    primary.mkdir()
    _git(primary, "init", "-q", "-b", "main")

    scripts_dir = primary / "scripts"
    scripts_dir.mkdir()
    shutil.copy2(INFLIGHT_SRC, scripts_dir / "inflight")
    (scripts_dir / "inflight").chmod(0o755)
    (primary / "README.md").write_text("root\n", encoding="utf-8")
    _git(primary, "add", "-A")
    _git(primary, "commit", "-q", "-m", "initial")

    b = primary / ".claude" / "worktrees" / "b"
    _git(primary, "worktree", "add", "-q", "-b", "worktree-b", str(b), "main")

    (b / "feature.txt").write_text("line1\n", encoding="utf-8")
    _git(b, "add", "-A")
    _git(b, "commit", "-q", "-m", "commit 1")
    (b / "feature.txt").write_text("line1\nline2\n", encoding="utf-8")
    _git(b, "add", "-A")
    _git(b, "commit", "-q", "-m", "commit 2")

    # /land's squash-merge into main -- deliberately NOT followed by
    # resetting B's branch (unlike repo_trio): B still carries its own two
    # real commits, exactly the state gr331378's stuck branches were found in.
    _git(primary, "merge", "-q", "--squash", "worktree-b")
    _git(primary, "commit", "-q", "-m", "feature work (squashed)")

    cherry = _git(primary, "cherry", "main", "worktree-b").stdout
    assert cherry.count("+") == 2, (
        "fixture must reproduce git cherry reporting BOTH commits unmerged "
        "for this test to mean anything"
    )

    json_out = _run([str(primary / "scripts" / "inflight"), "--json"], primary).stdout
    bucket = _bucket_for(json_out, b)
    assert bucket["verdict"].startswith("in-main"), bucket
    assert bucket["bucket"] == "safe_remove", bucket


def test_inflight_keeps_true_unmerged_commit_as_has_unmerged_work(
    tmp_path: Path,
) -> None:
    """The negative guard against over-correcting the fallback: B's first
    commit is squash-merged into main, but B then goes on to add a SECOND
    commit whose diff was never merged anywhere. `merge-tree --write-tree`
    against main must NOT come out equal to main's own tree (the second
    commit's change is real, unabsorbed work), so the branch must stay
    `has_unmerged_work` -- the fallback must never mistake "some of this is
    absorbed" for "all of this is absorbed".
    """
    primary = tmp_path / "primary"
    primary.mkdir()
    _git(primary, "init", "-q", "-b", "main")

    scripts_dir = primary / "scripts"
    scripts_dir.mkdir()
    shutil.copy2(INFLIGHT_SRC, scripts_dir / "inflight")
    (scripts_dir / "inflight").chmod(0o755)
    (primary / "README.md").write_text("root\n", encoding="utf-8")
    _git(primary, "add", "-A")
    _git(primary, "commit", "-q", "-m", "initial")

    b = primary / ".claude" / "worktrees" / "b"
    _git(primary, "worktree", "add", "-q", "-b", "worktree-b", str(b), "main")

    (b / "feature.txt").write_text("line1\n", encoding="utf-8")
    _git(b, "add", "-A")
    _git(b, "commit", "-q", "-m", "commit 1")

    _git(primary, "merge", "-q", "--squash", "worktree-b")
    _git(primary, "commit", "-q", "-m", "feature work (squashed)")

    # B carries on with real, still-unmerged work.
    (b / "feature.txt").write_text("line1\nline2\n", encoding="utf-8")
    _git(b, "add", "-A")
    _git(b, "commit", "-q", "-m", "commit 2 (never merged)")

    json_out = _run([str(primary / "scripts" / "inflight"), "--json"], primary).stdout
    bucket = _bucket_for(json_out, b)
    assert bucket["bucket"] == "has_unmerged_work", bucket
    assert bucket["verdict"].startswith("↑"), bucket


def test_inflight_squash_absorbed_falls_back_gracefully_on_old_git(
    tmp_path: Path,
) -> None:
    """The explicit git-version guard: on a git that errors on `merge-tree
    --write-tree` (older than 2.38, or any other reason it fails), the
    fallback must swallow the failure rather than crash `set -uo pipefail`
    inflight, and the verdict must fall all the way back through to
    whatever `git cherry` already decided -- unabsorbed stays
    `has_unmerged_work`, never silently upgraded to safe_remove on a check
    that never actually ran.
    """
    primary = tmp_path / "primary"
    primary.mkdir()
    real_git = shutil.which("git")
    assert real_git, "need a real git on PATH to build the fixture through the shim"

    scripts_dir = primary / "scripts"
    scripts_dir.mkdir()
    shutil.copy2(INFLIGHT_SRC, scripts_dir / "inflight")
    (scripts_dir / "inflight").chmod(0o755)

    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    git_shim = fakebin / "git"
    git_shim.write_text(
        f"""#!/usr/bin/env bash
if [ "${{1:-}}" = "merge-tree" ] && [ "${{2:-}}" = "--write-tree" ]; then
    echo "error: unknown option '"'"'--write-tree'"'"'" >&2
    exit 129
fi
exec "{real_git}" "$@"
""",
        encoding="utf-8",
    )
    git_shim.chmod(0o755)

    env = _test_env()
    env["PATH"] = f"{fakebin}:{env['PATH']}"

    def _shimgit(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.returncode == 0, (args, result.stdout, result.stderr)
        return result

    _shimgit(primary, "init", "-q", "-b", "main")
    _shimgit(primary, "config", "user.email", "test@example.com")
    _shimgit(primary, "config", "user.name", "Test")
    (primary / "README.md").write_text("root\n", encoding="utf-8")
    _shimgit(primary, "add", "-A")
    _shimgit(primary, "commit", "-q", "-m", "initial")

    b = primary / ".claude" / "worktrees" / "b"
    _shimgit(primary, "worktree", "add", "-q", "-b", "worktree-b", str(b), "main")

    (b / "feature.txt").write_text("line1\n", encoding="utf-8")
    _shimgit(b, "add", "-A")
    _shimgit(b, "commit", "-q", "-m", "commit 1")
    (b / "feature.txt").write_text("line1\nline2\n", encoding="utf-8")
    _shimgit(b, "add", "-A")
    _shimgit(b, "commit", "-q", "-m", "commit 2")

    _shimgit(primary, "merge", "-q", "--squash", "worktree-b")
    _shimgit(primary, "commit", "-q", "-m", "feature work (squashed)")

    # Confirm the shim actually intercepts before trusting the result below.
    probe = subprocess.run(
        ["git", "merge-tree", "--write-tree", "main", "worktree-b"],
        cwd=str(primary),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert probe.returncode != 0, "shim must fail merge-tree --write-tree"

    result = subprocess.run(
        [str(primary / "scripts" / "inflight"), "--json"],
        cwd=str(primary),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    bucket = _bucket_for(result.stdout, b)
    assert bucket["bucket"] == "has_unmerged_work", bucket
    assert bucket["verdict"].startswith("↑"), bucket


# --- gr331378: scripts/reap-test-dbs's abandoned-but-present carve-out ---
#
# The carve-out is only reachable through the script's very first line
# (`docker ps -a ... || exit 0`), so it cannot be exercised at all without
# something answering to `docker` on PATH -- and this repo's real Docker
# daemon runs actual sibling worktrees' compose projects that must never be
# touched by a test. The tests below build a fully synthetic `docker`
# (`_FAKE_DOCKER_SCRIPT`) driven entirely by fixture files, so the real
# daemon is never contacted. What genuinely can't be covered this way: the
# `docker inspect` / `docker ps --filter` OUTPUT SHAPES themselves (this
# fixture defines them, so a real-daemon format drift wouldn't be caught
# here) -- that half is only live-testable, e.g. by hand-verifying
# `scripts/reap-test-dbs --dry-run` against a real multi-day-old orphaned
# project.

_FAKE_DOCKER_SCRIPT = r"""#!/usr/bin/env bash
# Synthetic docker for scripts/reap-test-dbs tests -- NEVER touches the real
# daemon. Driven by files named by env vars:
#   FAKE_DOCKER_CONTAINERS  rows:
#       project|cid|service|config_files[|state|started_rfc3339|nexec|dbs]
#       (state defaults to running, started to '', nexec to 0, dbs to '')
#       dbs is a comma-separated catalog of database names; the literal
#       NOEXEC makes every `docker exec` on the container fail.
#   FAKE_DOCKER_CREATED     rows: cid|RFC3339-created-timestamp
#   FAKE_DOCKER_LOG         appended to on every `compose ... down|stop`
#                           call and every `docker start|stop <cid>`
#   FAKE_DOCKER_STARTED     cids `docker start`ed — a container `exec`able
#                           iff its row state is running or it is in here
set -u
CONTAINERS="${FAKE_DOCKER_CONTAINERS:?}"
CREATED="${FAKE_DOCKER_CREATED:?}"
LOG="${FAKE_DOCKER_LOG:?}"
STARTED="${FAKE_DOCKER_STARTED:?}"
args=("$@")
joined="$*"

case "${args[0]:-}" in
  ps)
    if [[ "$joined" == *"config_files"* ]]; then
        awk -F'|' '{print $1"|"$4}' "$CONTAINERS"
    elif [[ "$joined" == *"--filter"* ]]; then
        proj=""
        for a in "${args[@]}"; do
            case "$a" in
                label=com.docker.compose.project=*)
                    proj="${a#label=com.docker.compose.project=}"
                    ;;
            esac
        done
        if [[ "$joined" == *".State"* ]]; then
            awk -F'|' -v p="$proj" '$1==p {
                s = ($5 == "" ? "running" : $5)
                print $2"|"$3"|"s
            }' "$CONTAINERS"
        else
            awk -F'|' -v p="$proj" '$1==p {print $2"|"$3}' "$CONTAINERS"
        fi
    fi
    exit 0
    ;;
  inspect)
    cid="${args[$((${#args[@]}-1))]}"
    if [[ "$joined" == *"StartedAt"* ]]; then
        awk -F'|' -v c="$cid" '$2==c {
            n = ($7 == "" ? "0" : $7)
            print $6"|"n
        }' "$CONTAINERS"
    else
        awk -F'|' -v c="$cid" '$1==c {print $2}' "$CREATED"
    fi
    exit 0
    ;;
  network)
    # `network ls` answers from FAKE_DOCKER_NETWORKS (rows: name|project)
    # when set; `network rm` is logged as `network-rm|<name>`.
    if [ "${args[1]:-}" = "ls" ] && [ -n "${FAKE_DOCKER_NETWORKS:-}" ]; then
        cat "$FAKE_DOCKER_NETWORKS"
    elif [ "${args[1]:-}" = "rm" ]; then
        echo "network-rm|${args[2]:-}" >> "$LOG"
    fi
    exit 0
    ;;
  compose)
    proj=""
    verb=""
    for i in "${!args[@]}"; do
        if [ "${args[$i]}" = "-p" ]; then
            proj="${args[$((i+1))]}"
        fi
        case "${args[$i]}" in
            down|stop|up|rm) [ -z "$verb" ] && verb="${args[$i]}" ;;
        esac
    done
    echo "${verb:-down}|$proj" >> "$LOG"
    exit 0
    ;;
  start|stop)
    cid="${args[1]:-}"
    echo "${args[0]}|$cid" >> "$LOG"
    if [ "${args[0]}" = "start" ]; then
        grep -qxF "$cid" "$STARTED" 2>/dev/null || echo "$cid" >> "$STARTED"
    else
        grep -vxF "$cid" "$STARTED" > "$STARTED.tmp" 2>/dev/null || true
        mv "$STARTED.tmp" "$STARTED"
    fi
    exit 0
    ;;
  exec)
    cid="${args[1]:-}"
    dbs="$(awk -F'|' -v c="$cid" '$2==c {print $8; exit}' "$CONTAINERS")"
    [ "$dbs" = "NOEXEC" ] && exit 1
    rowstate="$(awk -F'|' -v c="$cid" \
        '$2==c {print ($5 == "" ? "running" : $5); exit}' "$CONTAINERS")"
    if [ "$rowstate" != "running" ] \
        && ! grep -qxF "$cid" "$STARTED" 2>/dev/null; then
        exit 1
    fi
    case "$joined" in
        *psql*)
            case ",$dbs," in *precis_dev*) echo 1 ;; esac
            ;;
    esac
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
"""


@pytest.fixture
def reap_db_repo(tmp_path: Path) -> dict[str, Path]:
    """A throwaway repo staging exactly what the carve-out needs:
    scripts/inflight (criterion 1 reads its `session` field verbatim),
    scripts/lib/compose-project.sh (project-name derivation), and
    scripts/reap-test-dbs itself -- plus one PRESENT worktree, `b`, whose
    `precis-test-b` project a synthetic `docker` (see `_FAKE_DOCKER_SCRIPT`)
    stands in for.
    """
    primary = tmp_path / "primary"
    primary.mkdir()
    _git(primary, "init", "-q", "-b", "main")

    scripts_dir = primary / "scripts"
    lib_dir = scripts_dir / "lib"
    lib_dir.mkdir(parents=True)
    hooks_dir = scripts_dir / "hooks"
    hooks_dir.mkdir()
    shutil.copy2(INFLIGHT_SRC, scripts_dir / "inflight")
    shutil.copy2(REAP_DB_SRC, scripts_dir / "reap-test-dbs")
    shutil.copy2(COMPOSE_PROJECT_LIB_SRC, lib_dir / "compose-project.sh")
    shutil.copy2(
        REPO_ROOT / "scripts" / "lib" / "lock-holder.sh",
        lib_dir / "lock-holder.sh",
    )
    shutil.copy2(SUBAGENT_TASK_STATE_SRC, hooks_dir / "subagent-task-state.py")
    (scripts_dir / "inflight").chmod(0o755)
    (scripts_dir / "reap-test-dbs").chmod(0o755)
    (primary / "README.md").write_text("root\n", encoding="utf-8")
    _git(primary, "add", "-A")
    _git(primary, "commit", "-q", "-m", "initial")

    b = primary / ".claude" / "worktrees" / "b"
    _git(primary, "worktree", "add", "-q", "-b", "worktree-b", str(b), "main")

    return {"primary": primary, "b": b}


def _iso_created(days_ago: float) -> str:
    dt = datetime.now(UTC) - timedelta(days=days_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000000000Z")


def _run_reap_test_dbs(
    primary: Path,
    tmp_path: Path,
    containers: list[str],
    created: list[str],
    dry_run: bool = False,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], str]:
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir(exist_ok=True)
    docker_bin = fakebin / "docker"
    docker_bin.write_text(_FAKE_DOCKER_SCRIPT, encoding="utf-8")
    docker_bin.chmod(0o755)

    data_dir = tmp_path / "fake-docker-data"
    data_dir.mkdir(exist_ok=True)
    containers_file = data_dir / "containers"
    created_file = data_dir / "created"
    log_file = data_dir / "log"
    started_file = data_dir / "started"
    containers_file.write_text(
        "".join(f"{row}\n" for row in containers), encoding="utf-8"
    )
    created_file.write_text("".join(f"{row}\n" for row in created), encoding="utf-8")
    log_file.write_text("", encoding="utf-8")
    started_file.write_text("", encoding="utf-8")

    env = _test_env()
    env["PATH"] = f"{fakebin}:{env.get('PATH', '')}"
    env["FAKE_DOCKER_CONTAINERS"] = str(containers_file)
    env["FAKE_DOCKER_CREATED"] = str(created_file)
    env["FAKE_DOCKER_LOG"] = str(log_file)
    env["FAKE_DOCKER_STARTED"] = str(started_file)
    if extra_env:
        env.update(extra_env)

    cmd = [str(primary / "scripts" / "reap-test-dbs")]
    if dry_run:
        cmd.append("--dry-run")
    result = subprocess.run(
        cmd, cwd=str(primary), env=env, capture_output=True, text=True, encoding="utf-8"
    )
    return result, log_file.read_text(encoding="utf-8")


def test_reap_test_dbs_carve_out_reaps_stale_present_project(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """The positive path: `b` exists, is sessionless, has no
    `.claude/purpose`, its project has nothing running but the test-db
    container, and that container has been up for 3 days (>= the 48h
    default) -- all four guards pass, so the carve-out downs it."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    containers = [f"precis-test-b|dbcid1|precis-test-db|{b}/docker/dev/compose.yaml"]
    created = [f"dbcid1|{_iso_created(3)}"]

    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "down|precis-test-b" in log, (result.stdout, result.stderr, log)
    assert "precis-test-b" in result.stdout
    assert "reaped" in result.stdout.lower()


def test_reap_test_dbs_carve_out_holds_when_session_is_live(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """Guard 1: a live session lock on `b` (naming this test process's own,
    definitely-alive pid) must block the carve-out even though the other
    three guards would otherwise pass."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    _git(primary, "worktree", "lock", str(b), "--reason", f"pid {os.getpid()}")
    try:
        containers = [
            f"precis-test-b|dbcid1|precis-test-db|{b}/docker/dev/compose.yaml"
        ]
        created = [f"dbcid1|{_iso_created(3)}"]
        result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
        assert result.returncode == 0, result.stderr
        assert "down|precis-test-b" not in log, log
    finally:
        _git(primary, "worktree", "unlock", str(b))


def test_reap_test_dbs_carve_out_holds_when_purpose_is_fresh(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """Guard 2: a fresh `.claude/purpose` (mirroring reap-worktrees' own
    tripwire) blocks the carve-out even though nothing else about `b`
    changed."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    purpose_dir = b / ".claude"
    purpose_dir.mkdir(parents=True, exist_ok=True)
    (purpose_dir / "purpose").write_text("mid-task work\n", encoding="utf-8")

    containers = [f"precis-test-b|dbcid1|precis-test-db|{b}/docker/dev/compose.yaml"]
    created = [f"dbcid1|{_iso_created(3)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "down|precis-test-b" not in log, log


def test_reap_test_dbs_carve_out_holds_when_another_container_is_running(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """Guard 3: a second, non-test-db container in the same project (a
    `precis-gate` or `run --rm` container) means a gate is actually in
    flight right now -- must never be downed out from under it."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    containers = [
        f"precis-test-b|dbcid1|precis-test-db|{b}/docker/dev/compose.yaml",
        f"precis-test-b|gatecid1|precis-gate|{b}/docker/dev/compose.yaml",
    ]
    created = [f"dbcid1|{_iso_created(3)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "down|precis-test-b" not in log, log


def test_reap_test_dbs_carve_out_holds_when_db_container_is_too_young(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """Guard 4: a test-db container that's only been up an hour is almost
    certainly mid-use -- must not be downed just because the other three
    guards happen to pass."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    containers = [f"precis-test-b|dbcid1|precis-test-db|{b}/docker/dev/compose.yaml"]
    created = [f"dbcid1|{_iso_created(1 / 24)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "down|precis-test-b" not in log, log


def _agent_tree(primary: Path) -> Path:
    agent = primary / ".claude" / "worktrees" / "agent-a1b2c3"
    _git(
        primary,
        "worktree",
        "add",
        "-q",
        "-b",
        "worktree-agent-a1b2c3",
        str(agent),
        "main",
    )
    return agent


def test_reap_test_dbs_reaps_an_agent_trees_db_after_two_hours(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """2026-10-03: 7 idle `agent-*` test-dbs 3-27 h old used up docker's
    address pools and every scripts/test in the fleet failed. A subagent
    never resumes its session, so its db ages out at 2 h, not 48 h; the
    thread tree `b` in the same state (3 h) is the control and stays."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    agent = _agent_tree(primary)
    containers = [
        f"precis-test-agent-a1b2c3|dbcid1|precis-test-db|{agent}/docker/dev/compose.yaml",
        f"precis-test-b|dbcid2|precis-test-db|{b}/docker/dev/compose.yaml",
    ]
    created = [f"dbcid1|{_iso_created(3 / 24)}", f"dbcid2|{_iso_created(3 / 24)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "down|precis-test-agent-a1b2c3" in log, (result.stdout, log)
    assert "down|precis-test-b" not in log, log


def test_reap_test_dbs_holds_an_agent_trees_db_younger_than_two_hours(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    primary = reap_db_repo["primary"]
    agent = _agent_tree(primary)
    containers = [
        f"precis-test-agent-a1b2c3|dbcid1|precis-test-db|{agent}/docker/dev/compose.yaml"
    ]
    created = [f"dbcid1|{_iso_created(1 / 24)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "down|precis-test-agent-a1b2c3" not in log, log


def test_reap_test_dbs_holds_an_agent_task_db_while_task_is_live(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """A marker scoped to the agent's own tree (what a worktree-isolated
    task records — gr513859) protects that tree's project: criterion 1 of
    the carve-out holds its db even past the 2 h agent threshold."""
    primary = reap_db_repo["primary"]
    agent = _agent_tree(primary)
    _subagent_event(primary, "start", "task-db-live", cwd=agent)
    try:
        containers = [
            f"precis-test-agent-a1b2c3|dbcid1|precis-test-db|{agent}/docker/dev/compose.yaml"
        ]
        created = [f"dbcid1|{_iso_created(3 / 24)}"]
        result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
        assert result.returncode == 0, result.stderr
        assert "down|precis-test-agent-a1b2c3" not in log, log
    finally:
        _subagent_event(primary, "stop", "task-db-live")


def test_reap_test_dbs_holds_orphaned_agent_db_while_task_is_live(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """The isolation-worktree fallback: the marker scopes to a tree that is
    already GONE (the task fell back to the parent) — `check` still finds
    it through the surviving ancestors, and the orphaned project stays."""
    primary = reap_db_repo["primary"]
    gone = primary / ".claude" / "worktrees" / "agent-gone"
    _subagent_event(primary, "start", "task-orphan-db", cwd=gone)
    try:
        containers = [
            f"precis-test-agent-gone|dbcid1|precis-test-db|{gone}/docker/dev/compose.yaml"
        ]
        created = [f"dbcid1|{_iso_created(3 / 24)}"]
        result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
        assert result.returncode == 0, result.stderr
        assert "down|precis-test-agent-gone" not in log, log
    finally:
        _subagent_event(primary, "stop", "task-orphan-db")


def test_reap_test_dbs_reaps_other_projects_while_a_task_is_live(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """gr513859, the reported freeze: a task scoped to agent tree A — its
    marker written by the parent in main — protects ONLY A's project. The
    gone tree's project still reaps in the same run (the old whole-run
    `check $ROOT` kept it whenever any task was live anywhere)."""
    primary = reap_db_repo["primary"]
    agent = _agent_tree(primary)
    _subagent_event(primary, "start", "task-scoped", cwd=agent)
    gone = primary / ".claude" / "worktrees" / "gone-b"
    try:
        containers = [
            f"precis-test-agent-a1b2c3|dbcid1|precis-test-db|{agent}/docker/dev/compose.yaml",
            f"precis-test-gone-b|dbcid2|precis-test-db|{gone}/docker/dev/compose.yaml",
        ]
        created = [f"dbcid1|{_iso_created(3 / 24)}", f"dbcid2|{_iso_created(3 / 24)}"]
        result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
        assert result.returncode == 0, result.stderr
        assert "down|precis-test-gone-b" in log, (result.stdout, log)
        assert "down|precis-test-agent-a1b2c3" not in log, log
    finally:
        _subagent_event(primary, "stop", "task-scoped")


def test_reap_test_dbs_keeps_stack_whose_db_holds_precis_dev(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """gr613540: `scripts/dev db-up`'s precis_dev lives inside the same
    precis-test-db container `down -v` deletes. Guard 6: every other guard
    passes, yet a db serving precis_dev* must never be downed."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    containers = [
        f"precis-test-b|dbcid1|precis-test-db|{b}/docker/dev/compose.yaml||||precis_dev"
    ]
    created = [f"dbcid1|{_iso_created(3)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "down|precis-test-b" not in log, log
    assert "keeping precis-test-b" in result.stdout
    assert "precis_dev" in result.stdout


def test_reap_test_dbs_keeps_stack_holding_a_precis_dev_variant(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """The guard matches the precis_dev* prefix, not just the literal —
    bench worlds are named precis_dev__<world> and share the same loss."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    containers = [
        f"precis-test-b|dbcid1|precis-test-db|{b}/docker/dev/compose.yaml"
        "||||precis_test,precis_dev__quick_abc"
    ]
    created = [f"dbcid1|{_iso_created(3)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "down|precis-test-b" not in log, log


def test_reap_test_dbs_starts_a_stopped_db_to_check_and_stops_it_back(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """A stopped db container can hold precis_dev just the same — the guard
    starts it, asks, and restores the stopped state it found."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    containers = [
        f"precis-test-b|dbcid1|precis-test-db|{b}/docker/dev/compose.yaml"
        "|exited|||precis_dev"
    ]
    created = [f"dbcid1|{_iso_created(3)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "down|precis-test-b" not in log, log
    assert "start|dbcid1" in log, log
    assert "stop|dbcid1" in log, log


def test_reap_test_dbs_reaps_a_stopped_db_without_precis_dev(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """The same start-and-ask path on a stopped db with no precis_dev still
    reaches `down -v` — and prints the one removal line the fix asks for."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    containers = [
        f"precis-test-b|dbcid1|precis-test-db|{b}/docker/dev/compose.yaml"
        "|exited|||precis_test"
    ]
    created = [f"dbcid1|{_iso_created(3)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "start|dbcid1" in log, log
    assert "down|precis-test-b" in log, (result.stdout, log)
    assert "reap-test-dbs: down -v precis-test-b" in result.stdout


def test_reap_test_dbs_keeps_stack_it_cannot_inspect(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """An uninspectable db counts as held: an unseen precis_dev is
    unrecoverable, a leaked stack is just re-judged next SessionStart."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    containers = [
        f"precis-test-b|dbcid1|precis-test-db|{b}/docker/dev/compose.yaml||||NOEXEC"
    ]
    created = [f"dbcid1|{_iso_created(3)}"]
    result, log = _run_reap_test_dbs(
        primary,
        tmp_path,
        containers,
        created,
        extra_env={"PRECIS_DEV_DB_CHECK_SECONDS": "0"},
    )
    assert result.returncode == 0, result.stderr
    assert "down|precis-test-b" not in log, log
    assert "could not inspect" in result.stdout


def test_reap_test_dbs_keeps_a_gone_trees_stack_holding_precis_dev(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """The label sweep's `down -v` (worktree already gone) is guarded too —
    an orphaned stack can still be the only copy of a dev world."""
    primary = reap_db_repo["primary"]
    gone = primary / ".claude" / "worktrees" / "gone-dev"
    containers = [
        f"precis-test-gone-dev|dbcid1|precis-test-db|{gone}/docker/dev/compose.yaml"
        "||||precis_dev"
    ]
    created = [f"dbcid1|{_iso_created(3)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "down|precis-test-gone-dev" not in log, log
    assert "keeping precis-test-gone-dev" in result.stdout


def test_reap_test_dbs_carve_out_dry_run_lists_without_downing(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """`--dry-run` reports the same candidate the live path would reap, but
    never actually calls `docker compose ... down`."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    containers = [f"precis-test-b|dbcid1|precis-test-db|{b}/docker/dev/compose.yaml"]
    created = [f"dbcid1|{_iso_created(3)}"]
    result, log = _run_reap_test_dbs(
        primary, tmp_path, containers, created, dry_run=True
    )
    assert result.returncode == 0, result.stderr
    assert log == "", "dry-run must never actually down anything"
    assert "precis-test-b" in result.stdout
    assert "would reap" in result.stdout.lower()


# ── gr544054: idle gate-stack stop + build-cache cap verify ──────────────
#
# scripts/ship leaves the warm precis-gate and its precis-test-db RUNNING
# after the gate finishes; the sweeps above never touch a project whose
# tree exists. The idle-stack pass `compose stop`s such a project once
# every liveness/activity guard says quiet for PRECIS_REAP_IDLE_STACK_
# SECONDS (2h default) — never `down`, so the stack survives for the next
# run. Rows below use the extended container format
# project|cid|service|config|state|started|nexec.


def _iso_started(hours_ago: float) -> str:
    dt = datetime.now(UTC) - timedelta(hours=hours_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000000000Z")


def _stack_rows(
    tree: Path,
    *,
    services: tuple[str, ...] = ("precis-test-db", "precis-gate"),
    state: str = "running",
    up_h: float = 3.0,
    nexec: int = 0,
) -> list[str]:
    return [
        "|".join(
            (
                "precis-test-b",
                f"cid-{svc}",
                svc,
                f"{tree}/docker/dev/compose.yaml",
                state,
                _iso_started(up_h),
                str(nexec if svc == "precis-gate" else 0),
            )
        )
        for svc in services
    ]


def _age_worktree(tree: Path, hours: float) -> None:
    """Backdate the git-activity files the idle-stop pass reads."""
    gd = Path((tree / ".git").read_text(encoding="utf-8").split("gitdir: ")[1].strip())
    t = time.time() - hours * 3600
    for p in (gd / "index", gd / "HEAD", gd / "logs" / "HEAD"):
        if p.exists():
            os.utime(p, (t, t))


def _worktree_gitdir(tree: Path) -> Path:
    return Path(
        (tree / ".git").read_text(encoding="utf-8").split("gitdir: ")[1].strip()
    )


def test_reap_test_dbs_stops_an_idle_gate_stack(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """The reported shape: a live session's tree, a gate+db pair up 3h,
    no run in flight — the project gets `compose stop`, never `down`."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    _age_worktree(b, 3)
    containers = _stack_rows(b)
    created = [f"cid-precis-test-db|{_iso_created(3 / 24)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "stop|precis-test-b" in log, (result.stdout, log)
    assert "stopped idle stack precis-test-b" in result.stdout
    assert "down|precis-test-b" not in log, log


def test_reap_test_dbs_stops_an_idle_db_only_stack(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """A bare test-db from a finished scripts/test run is a stack too."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    _age_worktree(b, 3)
    containers = _stack_rows(b, services=("precis-test-db",))
    created = [f"cid-precis-test-db|{_iso_created(3 / 24)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "stop|precis-test-b" in log, (result.stdout, log)
    assert "down|precis-test-b" not in log, log


def test_stopped_db_only_stack_still_reaches_the_carve_out(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """Regression for the ps -a read: a db-only project already STOPPED
    would be invisible to `docker ps` — the carve-out must still take it
    by container age (3d >= the 48h default) with `down -v`."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    _age_worktree(b, 80)
    containers = _stack_rows(b, services=("precis-test-db",), state="exited")
    created = [f"cid-precis-test-db|{_iso_created(3)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "down|precis-test-b" in log, (result.stdout, log)
    assert "stop|precis-test-b" not in log, log


def test_reap_test_dbs_idle_stop_dry_run_reports_without_stopping(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    _age_worktree(b, 3)
    containers = _stack_rows(b)
    created = [f"cid-precis-test-db|{_iso_created(3 / 24)}"]
    result, log = _run_reap_test_dbs(
        primary, tmp_path, containers, created, dry_run=True
    )
    assert result.returncode == 0, result.stderr
    assert log == "", "dry-run must never stop anything"
    assert "would stop" in result.stdout
    assert "precis-test-b" in result.stdout


def test_reap_test_dbs_keeps_a_fresh_stack(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """Idle < TTL: the tree's git mtimes are fresh (worktree just created)
    and the containers started an hour ago — left alone."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    containers = _stack_rows(b, up_h=1.0)
    created = [f"cid-precis-test-db|{_iso_created(1 / 24)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "stop|precis-test-b" not in log, log


def test_reap_test_dbs_idle_ttl_is_configurable(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    _age_worktree(b, 3)
    containers = _stack_rows(b)
    created = [f"cid-precis-test-db|{_iso_created(3 / 24)}"]
    result, log = _run_reap_test_dbs(
        primary,
        tmp_path,
        containers,
        created,
        extra_env={"PRECIS_REAP_IDLE_STACK_SECONDS": str(4 * 3600)},
    )
    assert result.returncode == 0, result.stderr
    assert "stop|precis-test-b" not in log, log


def test_reap_test_dbs_keeps_stack_with_other_running_service(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """A running `run --rm` pytest (precis-dev) means a run is in flight."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    _age_worktree(b, 3)
    containers = _stack_rows(
        b, services=("precis-test-db", "precis-gate", "precis-dev")
    )
    created = [f"cid-precis-test-db|{_iso_created(3 / 24)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "stop|precis-test-b" not in log, log


def test_reap_test_dbs_keeps_stack_with_exec_in_flight(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """An attached `compose exec` on the gate is a gate running right now."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    _age_worktree(b, 3)
    containers = _stack_rows(b, nexec=1)
    created = [f"cid-precis-test-db|{_iso_created(3 / 24)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "stop|precis-test-b" not in log, log


def test_reap_test_dbs_keeps_stack_while_test_run_marker_is_live(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """A live scripts/test pid marker in the tree's git dir — the run is
    in a container-less phase and must keep its stack."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    _age_worktree(b, 3)
    marker_dir = _worktree_gitdir(b) / "precis-test-runs"
    marker_dir.mkdir()
    marker = marker_dir / str(os.getpid())
    marker.write_text("", encoding="utf-8")
    old = time.time() - 3 * 3600
    os.utime(marker_dir, (old, old))
    os.utime(marker, (old, old))
    containers = _stack_rows(b)
    created = [f"cid-precis-test-db|{_iso_created(3 / 24)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "stop|precis-test-b" not in log, log


def test_reap_test_dbs_dead_marker_does_not_protect_the_stack(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """A marker whose pid is gone is stale evidence, not a live run: the
    idle stack still stops (the marker stays for scripts/test's own scan)."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    _age_worktree(b, 3)
    dead = subprocess.Popen(["true"])
    dead.wait()
    marker_dir = _worktree_gitdir(b) / "precis-test-runs"
    marker_dir.mkdir()
    dead_marker = marker_dir / str(dead.pid)
    dead_marker.write_text("", encoding="utf-8")
    # The marker dir's mtime is an activity signal — a crashed run's
    # marker dir reads as when it crashed, so backdate it past the TTL.
    old = time.time() - 3 * 3600
    os.utime(marker_dir, (old, old))
    os.utime(dead_marker, (old, old))
    containers = _stack_rows(b)
    created = [f"cid-precis-test-db|{_iso_created(3 / 24)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "stop|precis-test-b" in log, (result.stdout, log)
    assert dead_marker.exists()


def test_reap_test_dbs_keeps_stack_while_ship_lock_is_live(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """A live scripts/ship worktree lock — holder pid on this host — is a
    live gate-adjacent process even between compose calls."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    _age_worktree(b, 3)
    lock_dir = _worktree_gitdir(b) / "precis-ship-worktree.lock.d"
    lock_dir.mkdir()
    host = subprocess.run(
        ["hostname", "-s"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()
    (lock_dir / "holder").write_text(
        f"{b} pid={os.getpid()} host={host}\n", encoding="utf-8"
    )
    # Backdate the lock dir: only the live holder should protect the stack.
    old = time.time() - 3 * 3600
    os.utime(lock_dir, (old, old))
    containers = _stack_rows(b)
    created = [f"cid-precis-test-db|{_iso_created(3 / 24)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "stop|precis-test-b" not in log, log


def test_reap_test_dbs_keeps_stack_with_a_foreign_ship_lock(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """A holder naming another host can't be pid-judged here — keep."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    _age_worktree(b, 3)
    lock_dir = _worktree_gitdir(b) / "precis-ship-worktree.lock.d"
    lock_dir.mkdir()
    (lock_dir / "holder").write_text(
        f"{b} pid=1 host=some-other-host\n", encoding="utf-8"
    )
    old = time.time() - 3 * 3600
    os.utime(lock_dir, (old, old))
    containers = _stack_rows(b)
    created = [f"cid-precis-test-db|{_iso_created(3 / 24)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "stop|precis-test-b" not in log, log


def test_reap_test_dbs_gone_tree_project_still_downs_not_stops(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """The split stays: a project whose tree is gone still gets `down -v`
    from the label sweep, never `stop`."""
    primary = reap_db_repo["primary"]
    gone = primary / ".claude" / "worktrees" / "gone-tree"
    containers = [
        f"precis-test-gone-tree|cid1|precis-test-db|{gone}/docker/dev/compose.yaml"
    ]
    created = [f"cid1|{_iso_created(3 / 24)}"]
    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)
    assert result.returncode == 0, result.stderr
    assert "down|precis-test-gone-tree" in log, (result.stdout, log)
    assert "stop|precis-test-gone-tree" not in log, log


# ── orphaned remote gate refs (ci/<branch>) ──────────────────────────────
#
# scripts/ship --remote pushes ci/<branch> for check.yml and deletes it again
# only when the ship COMPLETES. A red gate the session then /qland's, or a
# ship killed mid-run, leaks the ref forever — twelve of them accumulated on
# the real remote before anyone looked. These pin the two conditions that
# make deleting one safe, and the two that must not.


def _commit_at(repo: Path, message: str, *, days_ago: int) -> None:
    """Commit with a committer date <days_ago> in the past — the sweep reads
    committerdate as its proxy for when the ref was pushed."""
    stamp = datetime.now(UTC) - timedelta(days=days_ago)
    iso = stamp.strftime("%Y-%m-%dT%H:%M:%S+0000")
    env = _test_env()
    env["GIT_COMMITTER_DATE"] = iso
    env["GIT_AUTHOR_DATE"] = iso
    result = subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", message],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture
def gate_ref_repo(tmp_path: Path) -> dict[str, Path]:
    """A repo with a real (bare, on-disk) ``origin`` carrying four gate refs:

    - ``ci/worktree-stale`` — 30 days old, no local branch: the leak.
    - ``ci/worktree-fresh`` — pushed today, no local branch: a gate that may
      still be running (a tree can be reaped while its own run is in flight,
      if a sibling landed the work).
    - ``ci/worktree-live`` — 30 days old, but ``worktree-live`` still exists
      locally: a tree is still on this work.
    - ``ci/feat/nested-name`` — 30-day-old orphan whose name carries a slash,
      so the ``ci/`` prefix strip is exercised on a real shape
      (``ci/feat/se-datum-measure-eval`` existed on the real remote).
    """
    origin = tmp_path / "origin.git"
    _run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], tmp_path)

    primary = tmp_path / "primary"
    primary.mkdir()
    _git(primary, "init", "-q", "-b", "main")
    scripts_dir = primary / "scripts"
    scripts_dir.mkdir()
    shutil.copy2(INFLIGHT_SRC, scripts_dir / "inflight")
    shutil.copy2(REAP_SRC, scripts_dir / "reap-worktrees")
    (scripts_dir / "lib").mkdir(exist_ok=True)
    for name in ("git-network.sh", "git_network.py"):
        shutil.copy2(REPO_ROOT / "scripts/lib" / name, scripts_dir / "lib" / name)
    (scripts_dir / "inflight").chmod(0o755)
    (scripts_dir / "reap-worktrees").chmod(0o755)
    (primary / ".gitignore").write_text(".claude/*\n", encoding="utf-8")
    (primary / "README.md").write_text("root\n", encoding="utf-8")
    _git(primary, "add", "-A")
    _git(primary, "commit", "-q", "-m", "initial")
    _git(primary, "remote", "add", "origin", str(origin))
    _git(primary, "push", "-q", "origin", "main")

    for name, days in (
        ("ci/worktree-stale", 30),
        ("ci/worktree-fresh", 0),
        ("ci/worktree-live", 30),
        ("ci/feat/nested-name", 30),
    ):
        _git(primary, "checkout", "-q", "-b", "_tmp_gate", "main")
        _commit_at(primary, f"gate push for {name}", days_ago=days)
        _git(primary, "push", "-q", "origin", f"_tmp_gate:refs/heads/{name}")
        _git(primary, "checkout", "-q", "main")
        _git(primary, "branch", "-q", "-D", "_tmp_gate")

    # Only this one keeps a local branch — the tree that is still working.
    _git(primary, "branch", "-q", "worktree-live", "main")
    _git(primary, "fetch", "-q", "origin")

    return {"primary": primary, "origin": origin}


def _origin_gate_refs(origin: Path) -> set[str]:
    out = _run(
        ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads/ci"], origin
    ).stdout
    return {line.strip() for line in out.splitlines() if line.strip()}


def test_sweep_deletes_only_the_stale_orphaned_gate_refs(
    gate_ref_repo: dict[str, Path],
) -> None:
    primary, origin = gate_ref_repo["primary"], gate_ref_repo["origin"]

    assert _origin_gate_refs(origin) == {
        "ci/worktree-stale",
        "ci/worktree-fresh",
        "ci/worktree-live",
        "ci/feat/nested-name",
    }

    result = subprocess.run(
        ["bash", str(primary / "scripts" / "reap-worktrees")],
        cwd=str(primary),
        env=_reap_env(PRECIS_REAP_GRACE_SECONDS="1"),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr

    # The two protections are the point: a ref pushed today may be a running
    # gate, and a live local branch means a tree is still on that work.
    assert _origin_gate_refs(origin) == {"ci/worktree-fresh", "ci/worktree-live"}
    assert "ci/worktree-stale" in result.stdout
    assert "ci/feat/nested-name" in result.stdout


def test_sweep_dry_run_reports_without_deleting(
    gate_ref_repo: dict[str, Path],
) -> None:
    primary, origin = gate_ref_repo["primary"], gate_ref_repo["origin"]

    result = subprocess.run(
        ["bash", str(primary / "scripts" / "reap-worktrees"), "--dry-run"],
        cwd=str(primary),
        env=_reap_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert "would delete" in result.stdout, result.stdout
    assert len(_origin_gate_refs(origin)) == 4


def test_sweep_honours_its_own_escape_hatch(
    gate_ref_repo: dict[str, Path],
) -> None:
    """PRECIS_NO_CI_REF_REAP=1 leaves the remote alone WITHOUT disabling the
    worktree reaping the script exists for — the two jobs are separately
    switchable (a machine that should never touch the remote still wants its
    shipped worktrees cleaned up)."""
    primary, origin = gate_ref_repo["primary"], gate_ref_repo["origin"]

    result = subprocess.run(
        ["bash", str(primary / "scripts" / "reap-worktrees")],
        cwd=str(primary),
        env=_reap_env(PRECIS_NO_CI_REF_REAP="1", PRECIS_REAP_GRACE_SECONDS="1"),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert len(_origin_gate_refs(origin)) == 4
    assert "gate ref" not in result.stdout


def test_sweep_is_silent_when_the_remote_is_unreachable(
    gate_ref_repo: dict[str, Path],
) -> None:
    """A SessionStart hook must never fail or hang on an offline machine: a
    dead origin is a silent skip, and the refs wait for the next session."""
    primary = gate_ref_repo["primary"]
    _git(primary, "remote", "set-url", "origin", str(primary / "does-not-exist.git"))

    result = subprocess.run(
        ["bash", str(primary / "scripts" / "reap-worktrees")],
        cwd=str(primary),
        env=_reap_env(PRECIS_REAP_GRACE_SECONDS="1"),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert "gate ref" not in result.stdout


# --- 2026-08-15 reap incident, defect 2: a lock whose reason
# carries no `pid <N>` (placed by hand: "live session 22516 recovery") rendered
# SESSION `locked`, and a merged+clean tree in that state bucketed safe_remove --
# so reap-worktrees unlocked and deleted it. It must now be needs_judgment.

_HAND_LOCK_REASON = "live session 22516 recovery"


def test_inflight_buckets_non_pid_lock_needs_judgment(
    guard_repo: dict[str, Path],
) -> None:
    """Merged + clean B locked with a reason that has no `pid <N>`: inflight
    can't prove the lock dead, so it must never say safe_remove."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    _git(primary, "worktree", "lock", str(b), "--reason", _HAND_LOCK_REASON)

    bucket = _bucket_for(
        _run([str(primary / "scripts" / "inflight"), "--json"], primary).stdout, b
    )
    assert bucket["verdict"] == "merged", bucket
    assert bucket["session"] == "locked", bucket
    assert bucket["bucket"] == "needs_judgment", bucket


def test_inflight_text_mode_omits_non_pid_lock_from_removable(
    guard_repo: dict[str, Path],
) -> None:
    """The text-mode REMOVABLE list (what reap-worktrees consumes) must not
    name a hand-locked worktree."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    _git(primary, "worktree", "lock", str(b), "--reason", _HAND_LOCK_REASON)

    out = _run([str(primary / "scripts" / "inflight")], primary).stdout
    assert not any(ln.startswith("Removable") for ln in out.splitlines()), out

    # Positive control: once unlocked the same tree IS listed, so the absence
    # above is the lock's doing, not a changed footer format.
    _git(primary, "worktree", "unlock", str(b))
    out = _run([str(primary / "scripts" / "inflight")], primary).stdout
    assert any(
        ln.startswith("Removable") and b.name in ln for ln in out.splitlines()
    ), out


def test_reap_worktrees_leaves_non_pid_locked_worktree_alone(
    guard_repo: dict[str, Path],
) -> None:
    primary, b = guard_repo["primary"], guard_repo["b"]
    _git(primary, "worktree", "lock", str(b), "--reason", _HAND_LOCK_REASON)

    result = subprocess.run(
        ["bash", str(primary / "scripts" / "reap-worktrees")],
        cwd=str(primary),
        env=_reap_env(PRECIS_REAP_GRACE_SECONDS="1"),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr

    assert b.exists()
    assert _lock_reason_for(primary, b) == _HAND_LOCK_REASON


def test_inflight_dead_pid_lock_still_buckets_safe_remove(
    guard_repo: dict[str, Path],
) -> None:
    """Control: the non-pid exclusion must not swallow an ordinary stale lock.
    (The slow live-then-dead test above covers this end to end; this is the
    fast inflight-only check.)"""
    primary, b = guard_repo["primary"], guard_repo["b"]
    dead = subprocess.Popen(["true"], env=_test_env())
    dead.wait(timeout=10)
    assert _wait_for(lambda: not _pid_alive(dead.pid), timeout=5.0)
    _git(primary, "worktree", "lock", str(b), "--reason", f"pid {dead.pid}")

    bucket = _bucket_for(
        _run([str(primary / "scripts" / "inflight"), "--json"], primary).stdout, b
    )
    assert bucket["session"] == f"dead-lock#{dead.pid}", bucket
    assert bucket["bucket"] == "safe_remove", bucket


def test_inflight_reads_another_users_live_pid_as_live(
    guard_repo: dict[str, Path],
) -> None:
    """A bare `kill -0` fails with EPERM on a live pid this user may not
    signal, and inflight read that as dead-lock → safe_remove. Deploys run
    as both `reto` and `deploy` on one controller, so a deploy render tree
    locked by the other user's live run was a reap candidate. pid 1 is
    always alive and, outside a root container, never ours."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    _git(
        primary,
        "worktree",
        "lock",
        str(b),
        "--reason",
        "pid 1 scripts/deploy render tree",
    )

    bucket = _bucket_for(
        _run([str(primary / "scripts" / "inflight"), "--json"], primary).stdout, b
    )
    assert bucket["session"] == "live#1", bucket
    assert bucket["bucket"] != "safe_remove", bucket


# --- idle-lock#: an alive lock pid with nothing running inside an idle tree --
# A long-lived parent session holds `git worktree lock` on every subagent /
# qland tree it created (2026-10-31: one pid, 156 trees). The pid is alive,
# so `live#` was wrong. idle-lock# needs: lsof shows no process cwd in the
# tree AND no activity for PRECIS_INFLIGHT_IDLE_LOCK_H hours. The fresh
# fixture commit is "recent activity"; H=0 stands in for "hours have passed".


def _fake_lsof(
    tmp_path: Path,
    cwds: list[Path],
    *,
    fail: bool | str = False,
    held: dict[Path, int] | None = None,
) -> dict[str, str]:
    """Env with a fake `lsof` first on PATH printing `-Fn` cwd records.

    ``held`` maps a file path to a pid: the fake answers a
    ``lsof -t -- <file>`` call (inflight's launch-dir probe) with that pid —
    the probe's own ``kill -0`` still decides live vs stale. Each path is
    emitted both as given and realpath'd: git may record either form for a
    worktree (``/var`` -> ``/private/var`` on macOS).

    ``fail=True`` exits 1 silently — an lsof that can't answer at all;
    ``fail="<msg>"`` exits 1 after printing it on stderr — an lsof that ran
    but failed THIS query.
    """
    fakebin = tmp_path / "fakebin-lsof"
    fakebin.mkdir(exist_ok=True)
    if fail:
        body = (
            f'printf "%s\\n" "{fail}" >&2\n' if isinstance(fail, str) else ""
        ) + "exit 1\n"
    else:
        held_cases = "".join(
            f'            "{form}") printf "%s\\n" {pid} ;;\n'
            for f, pid in (held or {}).items()
            for form in {str(f), str(f.resolve())}
        )
        body = (
            "for last; do :; done\n"
            'if [ "$1" = "-t" ]; then\n'
            '    case "$last" in\n'
            f"{held_cases}"
            "    esac\n"
            "else\n"
            "    printf 'p42\\nfcwd\\nn/\\n'\n"
            + "".join(f"    printf 'p42\\nfcwd\\nn{c}\\n'\n" for c in cwds)
            + "fi\n"
        )
    script = fakebin / "lsof"
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(0o755)
    env = _test_env()
    env["PATH"] = f"{fakebin}:{env['PATH']}"
    return env


def _inflight(primary: Path, env: dict[str, str], flag: str) -> str:
    return subprocess.run(
        [str(primary / "scripts" / "inflight"), flag],
        cwd=str(primary),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout


@pytest.fixture
def alive_pid():
    proc = subprocess.Popen(["sleep", "120"], env=_test_env())
    try:
        yield proc.pid
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_inflight_alive_lock_idle_tree_no_process_is_idle_lock(
    guard_repo: dict[str, Path], alive_pid: int, tmp_path: Path
) -> None:
    primary, b = guard_repo["primary"], guard_repo["b"]
    _git(primary, "worktree", "lock", str(b), "--reason", f"pid {alive_pid}")
    env = _fake_lsof(tmp_path, [tmp_path / "elsewhere"])
    env["PRECIS_INFLIGHT_IDLE_LOCK_H"] = "0"

    bucket = _bucket_for(_inflight(primary, env, "--json"), b)
    assert bucket["session"] == f"idle-lock#{alive_pid}", bucket
    assert bucket["bucket"] == "safe_remove", bucket


def test_inflight_idle_lock_agent_tree_merged_clean_is_safe_remove(
    guard_repo: dict[str, Path], alive_pid: int, tmp_path: Path
) -> None:
    primary = guard_repo["primary"]
    agent = primary / ".claude" / "worktrees" / "agent-a1b2c3"
    _git(
        primary,
        "worktree",
        "add",
        "-q",
        "-b",
        "worktree-agent-a1b2c3",
        str(agent),
        "main",
    )
    _git(
        primary,
        "worktree",
        "lock",
        str(agent),
        "--reason",
        f"claude agent a1b2c3 (pid {alive_pid})",
    )
    env = _fake_lsof(tmp_path, [])
    env["PRECIS_INFLIGHT_IDLE_LOCK_H"] = "0"

    bucket = _bucket_for(_inflight(primary, env, "--json"), agent)
    assert bucket["session"] == f"idle-lock#{alive_pid}", bucket
    assert bucket["bucket"] == "safe_remove", bucket


def test_inflight_alive_lock_with_process_cwd_inside_stays_live(
    guard_repo: dict[str, Path], alive_pid: int, tmp_path: Path
) -> None:
    primary, b = guard_repo["primary"], guard_repo["b"]
    _git(primary, "worktree", "lock", str(b), "--reason", f"pid {alive_pid}")
    # A process in a SUBDIRECTORY of the tree counts too.
    env = _fake_lsof(tmp_path, [b.resolve() / "src" / "deep"])
    env["PRECIS_INFLIGHT_IDLE_LOCK_H"] = "0"

    bucket = _bucket_for(_inflight(primary, env, "--json"), b)
    assert bucket["session"] == f"live#{alive_pid}", bucket
    assert bucket["bucket"] == "live_session", bucket


def test_inflight_alive_lock_with_recent_activity_stays_live(
    guard_repo: dict[str, Path], alive_pid: int, tmp_path: Path
) -> None:
    primary, b = guard_repo["primary"], guard_repo["b"]
    _git(primary, "worktree", "lock", str(b), "--reason", f"pid {alive_pid}")
    env = _fake_lsof(tmp_path, [tmp_path / "elsewhere"])  # default 6 h threshold

    bucket = _bucket_for(_inflight(primary, env, "--json"), b)
    assert bucket["session"] == f"live#{alive_pid}", bucket
    assert bucket["bucket"] == "live_session", bucket


def test_inflight_alive_lock_stays_live_when_lsof_fails(
    guard_repo: dict[str, Path], alive_pid: int, tmp_path: Path
) -> None:
    primary, b = guard_repo["primary"], guard_repo["b"]
    _git(primary, "worktree", "lock", str(b), "--reason", f"pid {alive_pid}")
    env = _fake_lsof(tmp_path, [], fail=True)
    env["PRECIS_INFLIGHT_IDLE_LOCK_H"] = "0"

    bucket = _bucket_for(_inflight(primary, env, "--json"), b)
    assert bucket["session"] == f"live#{alive_pid}", bucket
    assert bucket["bucket"] == "live_session", bucket


def test_for_hook_counts_only_live_not_idle_lock(
    guard_repo: dict[str, Path], alive_pid: int, tmp_path: Path
) -> None:
    primary, b = guard_repo["primary"], guard_repo["b"]
    _git(primary, "worktree", "lock", str(b), "--reason", f"pid {alive_pid}")
    env = _fake_lsof(tmp_path, [tmp_path / "elsewhere"])

    # Control: recent activity -> counted live.
    assert "(1 live," in _inflight(primary, env, "--for-hook")
    env["PRECIS_INFLIGHT_IDLE_LOCK_H"] = "0"
    out = _inflight(primary, env, "--for-hook")
    assert "(0 live," in out, out


def test_reap_worktrees_removes_an_idle_lock_tree(
    guard_repo: dict[str, Path], alive_pid: int, tmp_path: Path
) -> None:
    """End to end: an idle-lock# tree is unlocked then removed, while the
    lock pid (the long-lived parent) stays alive."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    _git(primary, "worktree", "lock", str(b), "--reason", f"pid {alive_pid}")
    env = _fake_lsof(tmp_path, [tmp_path / "elsewhere"])
    env["PRECIS_INFLIGHT_IDLE_LOCK_H"] = "0"
    env["PRECIS_REAP_GRACE_SECONDS"] = "0"

    result = subprocess.run(
        ["bash", str(primary / "scripts" / "reap-worktrees")],
        cwd=str(primary),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert not b.exists()
    assert _pid_alive(alive_pid)


# --- launch-dir marker (gr644716): a live holder of the tree's own ----------
# .claude/scheduled_tasks.lock means the tree is a live session's
# CLAUDE_PROJECT_DIR — hooks still resolve there — so it must never be a
# reap candidate, whatever the worktree lock (or its absence) says.


def _launch_marker(tree: Path) -> Path:
    marker = tree / ".claude" / "scheduled_tasks.lock"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("", encoding="utf-8")
    return marker


def test_inflight_launch_dir_marker_marks_unlocked_tree_live(
    guard_repo: dict[str, Path], alive_pid: int, tmp_path: Path
) -> None:
    """gr644716's reported shape: clean + merged + UNLOCKED, yet a live
    session's launch dir — the marker must flip safe_remove to live."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    marker = _launch_marker(b)
    env = _fake_lsof(tmp_path, [], held={marker: alive_pid})

    bucket = _bucket_for(_inflight(primary, env, "--json"), b)
    assert bucket["session"] == f"live#{alive_pid}", bucket
    assert bucket["bucket"] == "live_session", bucket


def test_inflight_idle_lock_with_launch_marker_stays_live(
    guard_repo: dict[str, Path], alive_pid: int, tmp_path: Path
) -> None:
    """The full incident mechanism: the lock demoted to idle-lock# (pid
    alive, nothing in the tree, idle for hours) while the session still
    holds its launch marker — it must read live#<holder>, not safe_remove.
    The holder is a DIFFERENT live pid than the lock's, so the upgrade can
    only have come from the marker."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    _git(primary, "worktree", "lock", str(b), "--reason", f"pid {alive_pid}")
    marker = _launch_marker(b)
    holder = subprocess.Popen(["sleep", "120"], env=_test_env())
    try:
        env = _fake_lsof(tmp_path, [tmp_path / "elsewhere"], held={marker: holder.pid})
        env["PRECIS_INFLIGHT_IDLE_LOCK_H"] = "0"

        bucket = _bucket_for(_inflight(primary, env, "--json"), b)
        assert bucket["session"] == f"live#{holder.pid}", bucket
        assert bucket["bucket"] == "live_session", bucket
    finally:
        holder.kill()
        holder.wait(timeout=10)


def test_inflight_dead_marker_holder_still_buckets_safe_remove(
    guard_repo: dict[str, Path], tmp_path: Path
) -> None:
    """A stale scheduled_tasks.lock — held by nobody alive — must not keep
    the tree off the reap list: the probe prints a pid but kill -0 is the
    verdict."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    marker = _launch_marker(b)
    dead = subprocess.Popen(["true"], env=_test_env())
    dead.wait(timeout=10)
    assert _wait_for(lambda: not _pid_alive(dead.pid), timeout=5.0)
    env = _fake_lsof(tmp_path, [], held={marker: dead.pid})

    bucket = _bucket_for(_inflight(primary, env, "--json"), b)
    assert bucket["bucket"] == "safe_remove", bucket


def test_reap_worktrees_keeps_a_live_launch_dir(
    guard_repo: dict[str, Path], alive_pid: int, tmp_path: Path
) -> None:
    """End to end: a marker-held launch tree survives a real reap run."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    marker = _launch_marker(b)
    env = _fake_lsof(tmp_path, [], held={marker: alive_pid})
    env["PRECIS_REAP_GRACE_SECONDS"] = "0"
    env["PRECIS_REAPED_SCRATCH_DIR"] = str(tmp_path / "reaped-scratch")

    result = subprocess.run(
        ["bash", str(primary / "scripts" / "reap-worktrees")],
        cwd=str(primary),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert b.exists()


def _no_lsof_env(tmp_path: Path) -> dict[str, str]:
    """PATH holding every tool ``scripts/inflight`` needs EXCEPT lsof —
    symlinks into a private bin dir, so ``command -v lsof`` really fails.
    (A fake `lsof` script can't fake absence: `command -v` skips a
    non-executable and finds the real binary further down a normal PATH.)
    """
    bindir = tmp_path / "nolsof-bin"
    bindir.mkdir(exist_ok=True)
    for tool in (
        "bash",
        "sh",
        "git",
        "awk",
        "dirname",
        "getconf",
        "sysctl",
        "stat",
        "date",
        "sed",
        "head",
        "mktemp",
        "rm",
        "grep",
        "python3",
        "env",
    ):
        real = shutil.which(tool)
        if real is not None:
            (bindir / tool).symlink_to(real)
    env = _test_env()
    env["PATH"] = str(bindir)
    return env


def test_inflight_marker_with_no_lsof_buckets_needs_judgment(
    guard_repo: dict[str, Path], tmp_path: Path
) -> None:
    """td645150: the marker exists but lsof is absent — 'cannot check' must
    never read as 'checked: nobody holds it'. Before the fix this exact
    state reached safe_remove."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    _launch_marker(b)

    bucket = _bucket_for(_inflight(primary, _no_lsof_env(tmp_path), "--json"), b)
    assert bucket["session"] == "launch-lock#?", bucket
    assert bucket["bucket"] == "needs_judgment", bucket


def test_inflight_marker_with_silent_lsof_failure_buckets_needs_judgment(
    guard_repo: dict[str, Path], tmp_path: Path
) -> None:
    """td645150: lsof present but silently exiting nonzero — indistinguishable
    from a clean 'no holders' by output alone, so the probe's self-check
    (`lsof -p $$` must always answer) is what catches it."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    _launch_marker(b)
    env = _fake_lsof(tmp_path, [], fail=True)

    bucket = _bucket_for(_inflight(primary, env, "--json"), b)
    assert bucket["session"] == "launch-lock#?", bucket
    assert bucket["bucket"] == "needs_judgment", bucket


def test_inflight_marker_with_lsof_error_output_buckets_needs_judgment(
    guard_repo: dict[str, Path], tmp_path: Path
) -> None:
    """An lsof that ran but reported an error (output on a nonzero exit) is
    'unknown', not 'no holder'."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    _launch_marker(b)
    env = _fake_lsof(tmp_path, [], fail="lsof: can't stat the file")

    bucket = _bucket_for(_inflight(primary, env, "--json"), b)
    assert bucket["session"] == "launch-lock#?", bucket
    assert bucket["bucket"] == "needs_judgment", bucket


def test_reap_worktrees_keeps_a_launch_dir_when_lsof_fails(
    guard_repo: dict[str, Path], tmp_path: Path
) -> None:
    """End to end: a marker tree whose holder can't be verified is never a
    reap candidate (td645150)."""
    primary, b = guard_repo["primary"], guard_repo["b"]
    _launch_marker(b)
    env = _fake_lsof(tmp_path, [], fail=True)
    env["PRECIS_REAP_GRACE_SECONDS"] = "0"
    env["PRECIS_REAPED_SCRATCH_DIR"] = str(tmp_path / "reaped-scratch")

    result = subprocess.run(
        ["bash", str(primary / "scripts" / "reap-worktrees")],
        cwd=str(primary),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert b.exists()


# --- reap-worktrees --report: the read-only census --------------------------
# A dedicated fixture (not repo_trio/guard_repo): the report reads
# `origin/main`, so this repo fakes the remote-tracking ref by hand
# (git update-ref — no remote needed) and populates EVERY bucket the census
# prints: one worktree per row, plus branchless branches covering
# merged / landed / unique.


@pytest.fixture
def report_repo(tmp_path: Path) -> dict[str, Any]:
    """A throwaway repo exercising every ``--report`` bucket.

    Worktrees (all under ``primary/.claude/worktrees``, ``.claude``
    gitignored):

      wt-gone      dir deleted after add        -> missing dir (prunable)
      wt-lock-live locked ``pid 1``             -> locked (holder live)
      wt-lock-dead locked ``pid <dead>``        -> locked (holder dead)
      wt-lock-dirty dead lock + tracked edit     -> dirty
      wt-lock-untracked dead lock + untracked    -> dirty
      wt-dirty     tracked edit on README       -> dirty
      wt-runbook   edits only the shared runbook -> dirty (runbook only)
      wt-untracked untracked file only          -> dirty
      wt-merged    tip is an ancestor of main   -> clean+merged
      wt-landed    2 commits, squash-landed     -> clean+merged (landed)
      wt-unmerged  1 unique commit              -> clean+unmerged

    Branchless branches: ``merged-br`` + ``m0..m8`` (ancestors — 10 total,
    over the report's 8-name list cap so the ``+N more`` tail shows),
    ``landed-br`` (a multi-commit squash ``git cherry`` can never see) and
    ``unique-br``. ``refs/remotes/origin/main`` is pinned at the final main
    tip AFTER every squash lands, so ancestor vs landed is unambiguous.
    """
    primary = tmp_path / "primary"
    primary.mkdir()
    _git(primary, "init", "-q", "-b", "main")

    scripts_dir = primary / "scripts"
    hooks_dir = scripts_dir / "hooks"
    hooks_dir.mkdir(parents=True)
    shutil.copy2(INFLIGHT_SRC, scripts_dir / "inflight")
    shutil.copy2(REAP_SRC, scripts_dir / "reap-worktrees")
    (scripts_dir / "lib").mkdir(exist_ok=True)
    for name in ("git-network.sh", "git_network.py"):
        shutil.copy2(REPO_ROOT / "scripts/lib" / name, scripts_dir / "lib" / name)
    shutil.copy2(SUBAGENT_TASK_STATE_SRC, hooks_dir / "subagent-task-state.py")
    (scripts_dir / "inflight").chmod(0o755)
    (scripts_dir / "reap-worktrees").chmod(0o755)

    runbook = primary / "docs" / "runbooks" / "memory-sibling-repos.md"
    runbook.parent.mkdir(parents=True)
    runbook.write_text("sibling repos\n", encoding="utf-8")
    (primary / ".gitignore").write_text(".claude/*\n", encoding="utf-8")
    (primary / "README.md").write_text("root\n", encoding="utf-8")
    _git(primary, "add", "-A")
    _git(primary, "commit", "-q", "-m", "initial")

    wt_root = primary / ".claude" / "worktrees"

    def wt_add(name: str) -> Path:
        p = wt_root / name
        _git(primary, "worktree", "add", "-q", "-b", name, str(p), "main")
        return p

    def commit_file(tree: Path, rel: str, msg: str) -> None:
        (tree / rel).write_text(msg + "\n", encoding="utf-8")
        _git(tree, "add", "-A")
        _git(tree, "commit", "-q", "-m", msg)

    # Branchless ancestors, planted at the initial commit so they stay
    # ancestors once main advances.
    initial = _git(primary, "rev-parse", "HEAD").stdout.strip()
    _git(primary, "branch", "merged-br", initial)
    for i in range(9):
        _git(primary, "branch", f"m{i}", initial)

    # Worktree rows first (created at the pre-squash tip where the bucket
    # needs it), landings interleaved.
    wt_add("wt-merged")
    wt_landed = wt_add("wt-landed")
    commit_file(wt_landed, "l1.txt", "landed part 1")
    commit_file(wt_landed, "l2.txt", "landed part 2")
    _git(primary, "merge", "-q", "--squash", "wt-landed")
    _git(primary, "commit", "-q", "-m", "wt-landed work (squashed)")

    # A branchless squash-landed branch: multi-commit so `git cherry`
    # reports both commits unmerged forever — only the merge-tree
    # content-equality test can see it landed.
    tmp_landed = wt_root / "tmp-landed"
    _git(primary, "worktree", "add", "-q", "-b", "landed-br", str(tmp_landed), "main")
    commit_file(tmp_landed, "a1.txt", "landed-br part 1")
    commit_file(tmp_landed, "a2.txt", "landed-br part 2")
    _git(primary, "merge", "-q", "--squash", "landed-br")
    _git(primary, "commit", "-q", "-m", "landed-br work (squashed)")
    _git(primary, "worktree", "remove", str(tmp_landed))

    tmp_unique = wt_root / "tmp-unique"
    _git(primary, "worktree", "add", "-q", "-b", "unique-br", str(tmp_unique), "main")
    commit_file(tmp_unique, "u.txt", "unique work")
    _git(primary, "worktree", "remove", str(tmp_unique))

    # Overtaken squash lands (the land-wu1-paging case): multi-commit
    # branches squash-landed, one file ADAPTED at squash time (the landing
    # writes a version the branch never had — the weak, touched-path proof)
    # and edited again on main after. Cherry can never match a multi-commit
    # squash and merge-tree conflicts rather than reproducing the base
    # tree, so only the blob-history tier can still see these as landed.
    # (A SINGLE-commit squash would already read in-main via cherry's
    # patch-id, never reaching this tier.)
    tmp_over = wt_root / "tmp-over"
    _git(primary, "worktree", "add", "-q", "-b", "overtaken-br", str(tmp_over), "main")
    commit_file(tmp_over, "over1.txt", "overtaken branch part 1")
    commit_file(tmp_over, "over.txt", "overtaken branch part 2")
    _git(primary, "merge", "-q", "--squash", "overtaken-br")
    (primary / "over.txt").write_text("adapted during the squash\n", encoding="utf-8")
    _git(primary, "add", "over.txt")
    _git(primary, "commit", "-q", "-m", "overtaken-br work (squashed)")
    _git(primary, "worktree", "remove", str(tmp_over))
    (primary / "over.txt").write_text(
        "overtaken, then edited on main\n", encoding="utf-8"
    )
    _git(primary, "add", "-A")
    _git(primary, "commit", "-q", "-m", "main edits over.txt after the land")

    wt_overtaken = wt_add("wt-overtaken")
    commit_file(wt_overtaken, "over3.txt", "overtaken worktree part 1")
    commit_file(wt_overtaken, "over2.txt", "overtaken worktree part 2")
    _git(primary, "merge", "-q", "--squash", "wt-overtaken")
    (primary / "over2.txt").write_text("adapted during the squash\n", encoding="utf-8")
    _git(primary, "add", "over2.txt")
    _git(primary, "commit", "-q", "-m", "wt-overtaken work (squashed)")
    (primary / "over2.txt").write_text(
        "overtaken, then edited on main\n", encoding="utf-8"
    )
    _git(primary, "add", "-A")
    _git(primary, "commit", "-q", "-m", "main edits over2.txt after the land")

    wt_unmerged = wt_add("wt-unmerged")
    commit_file(wt_unmerged, "unmerged.txt", "unmerged work")

    wt_dirty = wt_add("wt-dirty")
    (wt_dirty / "README.md").write_text("dirty\n", encoding="utf-8")
    wt_runbook = wt_add("wt-runbook")
    (wt_runbook / "docs" / "runbooks" / "memory-sibling-repos.md").write_text(
        "edited locally\n", encoding="utf-8"
    )
    wt_untracked = wt_add("wt-untracked")
    (wt_untracked / "scratch-notes.txt").write_text("loose\n", encoding="utf-8")

    wt_lock_live = wt_add("wt-lock-live")
    _git(primary, "worktree", "lock", str(wt_lock_live), "--reason", "pid 1")
    dead = subprocess.Popen(["true"], env=_test_env())
    dead.wait(timeout=10)
    dead_pid = dead.pid
    assert _wait_for(lambda: not _pid_alive(dead_pid), timeout=5.0)
    wt_lock_dead = wt_add("wt-lock-dead")
    _git(
        primary,
        "worktree",
        "lock",
        str(wt_lock_dead),
        "--reason",
        f"pid {dead_pid}",
    )
    wt_lock_dirty = wt_add("wt-lock-dirty")
    (wt_lock_dirty / "README.md").write_text("dirty\n", encoding="utf-8")
    wt_lock_untracked = wt_add("wt-lock-untracked")
    (wt_lock_untracked / "notes.txt").write_text("loose\n", encoding="utf-8")
    for tree in (wt_lock_dirty, wt_lock_untracked):
        _git(primary, "worktree", "lock", str(tree), "--reason", f"pid {dead_pid}")

    wt_gone = wt_add("wt-gone")
    shutil.rmtree(wt_gone)

    # Pin the remote-tracking ref the report reads, after every squash has
    # landed on main.
    _git(primary, "update-ref", "refs/remotes/origin/main", "main")

    return {"primary": primary, "wt_root": wt_root, "dead_pid": dead_pid}


def test_reap_worktrees_report_buckets_and_removes_nothing(
    report_repo: dict[str, Any],
) -> None:
    """``--report`` prints every bucket with the right counts and names, and
    changes nothing: same worktree list, same branches, same locks, every
    checkout dir still on disk — including wt-merged, which a real reap
    WOULD remove (clean + merged + unlocked), proving the report path never
    reaches the reap machinery.
    """
    primary = report_repo["primary"]
    wt_root = report_repo["wt_root"]
    dead_pid = report_repo["dead_pid"]
    assert isinstance(primary, Path) and isinstance(wt_root, Path)

    wt_before = _git(primary, "worktree", "list", "--porcelain").stdout
    br_before = _git(
        primary, "for-each-ref", "refs/heads", "--format=%(refname)"
    ).stdout

    # PRECIS_NO_AUTOREAP=1 gates reaping, not reading; the huge grace
    # seconds would make an accidental grace sleep show up as a hang, not a
    # wrong count.
    result = subprocess.run(
        ["bash", str(primary / "scripts" / "reap-worktrees"), "--report"],
        cwd=str(primary),
        env=_reap_env(PRECIS_NO_AUTOREAP="1", PRECIS_REAP_GRACE_SECONDS="300"),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout

    counts: dict[str, int] = {}
    for ln in out.splitlines():
        m = re.match(r"^\s*(\d+)\s{2,}([^:]+?)(?::\s.*)?$", ln)
        if m:
            counts[m.group(2).strip()] = int(m.group(1))

    assert re.search(r"^worktrees \(excl\. primary\): 12$", out, re.M), out
    assert counts["missing dir (prunable)"] == 1, out
    assert counts["locked (holder live)"] == 1, out
    assert counts["locked (holder dead)"] == 1, out
    assert counts["dirty"] == 4, out
    dirty_line = next(line for line in out.splitlines() if "  dirty:" in line)
    assert {"wt-lock-dirty", "wt-lock-untracked"} <= set(
        dirty_line.split(": ", 1)[1].split(", ")
    ), out
    assert counts["dirty (docs/runbooks/memory-sibling-repos.md only)"] == 1, out
    assert counts["clean+merged"] == 3, out
    assert counts["of which landed (tree == origin/main)"] == 1, out
    assert counts["of which landed (content on main, since overtaken)"] == 1, out
    assert counts["clean+unmerged"] == 1, out
    assert re.search(r"^branches with no worktree: 13$", out, re.M), out
    assert counts["merged (ancestor of origin/main)"] == 10, out
    assert counts["landed (merge-tree == origin/main)"] == 1, out
    assert counts["landed (content on main, since overtaken)"] == 1, out
    assert counts["unique"] == 1, out

    for name in (
        "wt-gone",
        "wt-landed",
        "wt-overtaken",
        "wt-unmerged",
        "landed-br",
        "overtaken-br",
        "unique-br",
    ):
        assert name in out, (name, out)
    # 10 merged branches over the 8-name cap -> a "+2 more" tail.
    assert "+2 more" in out, out
    assert "reaped" not in out and "deleted" not in out, out

    full = subprocess.run(
        [
            "bash",
            str(primary / "scripts" / "reap-worktrees"),
            "--report",
            "--full",
        ],
        cwd=str(primary),
        env=_test_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert full.returncode == 0, full.stderr
    assert "+2 more" not in full.stdout, full.stdout
    assert "m8" in full.stdout and "merged-br" in full.stdout, full.stdout

    # Nothing removed, unlocked, pruned or deleted: identical worktree and
    # branch inventories, locks intact, every checkout still on disk.
    assert _git(primary, "worktree", "list", "--porcelain").stdout == wt_before
    assert (
        _git(primary, "for-each-ref", "refs/heads", "--format=%(refname)").stdout
        == br_before
    )
    for name in (
        "wt-merged",
        "wt-landed",
        "wt-overtaken",
        "wt-unmerged",
        "wt-dirty",
        "wt-runbook",
        "wt-untracked",
        "wt-lock-live",
        "wt-lock-dead",
    ):
        assert (wt_root / name).is_dir(), name
    assert _lock_reason_for(primary, wt_root / "wt-lock-live") == "pid 1"
    assert _lock_reason_for(primary, wt_root / "wt-lock-dead") == f"pid {dead_pid}"


# --- gr741695: factory attempt clones are not worktrees -----------------
#
# `slice-td<todo>-j<job>` / `slice-td<todo>-land-j<job>` folders under
# .claude/worktrees are standalone clones: the worktree list never shows
# them, so scripts/inflight and the worktree reapers never see them. The two
# reap-test-dbs passes that reach a folder by way of its compose project
# (idle-stack stop, bare-network sweep) must leave a present one alone.


def _clone_into(primary: Path, name: str) -> Path:
    clone = primary / ".claude" / "worktrees" / name
    subprocess.run(
        ["git", "clone", "-q", "--local", str(primary), str(clone)],
        check=True,
        capture_output=True,
    )
    old = time.time() - 30 * 3600
    for rel in ("index", "HEAD", "logs/HEAD"):
        p = clone / ".git" / rel
        if p.exists():
            os.utime(p, (old, old))
    return clone


@pytest.mark.parametrize("name", ["slice-td5-j6", "slice-td5-land-j7"])
def test_reap_test_dbs_leaves_a_present_attempt_clone_stack_running(
    reap_db_repo: dict[str, Path], tmp_path: Path, name: str
) -> None:
    """An idle, sessionless clone whose db and warm gate are up for days:
    neither the carve-out (worktrees only) nor the idle-stack stop (which
    reads the folder off the container label) may stop or down it."""
    primary = reap_db_repo["primary"]
    clone = _clone_into(primary, name)
    proj = f"precis-test-{name}"
    cfg = f"{clone}/docker/dev/compose.yaml"
    containers = [
        f"{proj}|dbcid1|precis-test-db|{cfg}|running|2020-01-01T00:00:00Z|0",
        f"{proj}|gatecid1|precis-gate|{cfg}|running|2020-01-01T00:00:00Z|0",
    ]
    created = [f"dbcid1|{_iso_created(3)}", f"gatecid1|{_iso_created(3)}"]

    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)

    assert result.returncode == 0, result.stderr
    assert proj not in log, (result.stdout, log)
    assert proj not in result.stdout


def test_reap_test_dbs_idle_stack_stop_still_stops_a_real_worktree(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """Control for the test above: the same stack on a registered worktree
    IS stopped, so the clone case passes because of the skip, not because
    the pass never fires in this fixture."""
    primary, b = reap_db_repo["primary"], reap_db_repo["b"]
    old = time.time() - 30 * 3600
    gitdir = Path((b / ".git").read_text(encoding="utf-8").split("gitdir: ")[1].strip())
    for p in (gitdir / "index", gitdir / "HEAD", gitdir / "logs" / "HEAD"):
        if p.exists():
            os.utime(p, (old, old))
    cfg = f"{b}/docker/dev/compose.yaml"
    containers = [
        f"precis-test-b|dbcid1|precis-test-db|{cfg}|running|2020-01-01T00:00:00Z|0",
        f"precis-test-b|gatecid1|precis-gate|{cfg}|running|2020-01-01T00:00:00Z|0",
    ]
    created = [f"dbcid1|{_iso_created(0.1)}", f"gatecid1|{_iso_created(0.1)}"]

    result, log = _run_reap_test_dbs(primary, tmp_path, containers, created)

    assert result.returncode == 0, result.stderr
    assert "stop|precis-test-b" in log, (result.stdout, result.stderr, log)


def test_reap_test_dbs_gone_attempt_clone_stack_is_still_reconciled(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """A stack whose clone folder no longer exists cannot be live: the label
    sweep still downs it (with -v), as it does for any gone tree."""
    primary = reap_db_repo["primary"]
    gone = primary / ".claude" / "worktrees" / "slice-td5-j6"
    containers = [
        f"precis-test-slice-td5-j6|dbcid1|precis-test-db|{gone}/docker/dev/compose.yaml"
    ]
    result, log = _run_reap_test_dbs(
        primary, tmp_path, containers, [f"dbcid1|{_iso_created(3)}"]
    )
    assert result.returncode == 0, result.stderr
    assert "down|precis-test-slice-td5-j6" in log, (result.stdout, log)


def test_reap_test_dbs_keeps_the_network_of_a_present_attempt_clone(
    reap_db_repo: dict[str, Path], tmp_path: Path
) -> None:
    """The bare-network sweep removes a container-less project's network
    unless a worktree mints the name. A present attempt clone between two
    compose runs has no container: its network stays; the network of a
    folder that is gone goes."""
    primary = reap_db_repo["primary"]
    _clone_into(primary, "slice-td5-j6")
    nets = tmp_path / "networks"
    nets.write_text(
        "precis-test-slice-td5-j6_default|precis-test-slice-td5-j6\n"
        "precis-test-slice-td5-j9_default|precis-test-slice-td5-j9\n",
        encoding="utf-8",
    )
    result, log = _run_reap_test_dbs(
        primary, tmp_path, [], [], extra_env={"FAKE_DOCKER_NETWORKS": str(nets)}
    )
    assert result.returncode == 0, result.stderr
    assert "network-rm|precis-test-slice-td5-j9_default" in log, (result.stdout, log)
    assert "network-rm|precis-test-slice-td5-j6_default" not in log, log
