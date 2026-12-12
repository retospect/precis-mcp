"""``scripts/ship --checked --gate-only`` / ``--full --gate-only``: gate a tree, land nothing.

The fleet lands reviewed branches in trains: members stacked, one gate on
the tip, then each member lands in order. The evidence is a gate run on the
exact final tree, so this mode runs the same selection and gate legs as the
landing modes on the CURRENT tree as it is, and stops: no WIP commit, no
squash, no rebase, no ruff autofix amend, no push, no local-main move, no
land notes. It prints the verdict, the selected-target count and the tree
hash, and exits 0 only on green.

Like ``tests/test_ship_narrow_lock.py`` these run the real ``scripts/ship``
against real git (a bare origin, a primary clone, linked worktrees) with the
container gate replaced by the ``PRECIS_SHIP_TEST_GATE_CMD`` seam.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.test_ship_narrow_lock import _BASH, Rig

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the shipped bash script is POSIX-only"
)

#: A gate that records the command ship handed it, then passes (or fails).
_RECORDING_GATE = r"""#!/usr/bin/env bash
set -u
d="$PRECIS_FAKE_LINT_DIR"
printf '%s\n' "$PRECIS_SHIP_TEST_GATE_ARG" >> "$d/args.log"
name="$(basename "$PWD")"
echo run >> "$d/$name.runs"
if [ "${PRECIS_FAKE_LINT_FAIL:-0}" = 1 ]; then
    echo "ruff: found 1 error"
    exit 1
fi
"""


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    r = Rig(tmp_path)
    yield r
    r.release()


def _run(rig: Rig, wt: Path, *flags: str, **env: str) -> tuple[int, str]:
    """Run scripts/ship with no -m: gate-only must not need a message."""
    proc = subprocess.run(
        [_BASH, "scripts/ship", *flags],
        cwd=wt,
        env={**rig.env, "PRECIS_FAKE_LINT_SLEEP": "1", **env},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    return proc.returncode, proc.stdout + proc.stderr


def _recording_env(rig: Rig) -> dict[str, str]:
    script = rig.root / "recording_gate.sh"
    script.write_text(_RECORDING_GATE, encoding="utf-8")
    return {"PRECIS_SHIP_TEST_GATE_CMD": f"{_BASH} {script}"}


def _gate_commands(rig: Rig) -> list[str]:
    return (rig.lintdir / "args.log").read_text(encoding="utf-8").splitlines()


def _stacked(rig: Rig, name: str) -> Path:
    """A two-commit branch whose subjects would fail a normal ship's subject
    lint (no type(scope) prefix): gate-only needs no message and no squash."""
    wt = rig.worktree(name, {f"{name}.txt": "one\n"})
    (wt / f"{name}2.txt").write_text("two\n", encoding="utf-8")
    rig.g(wt, "add", "-A")
    rig.g(wt, "commit", "-q", "-m", f"more {name}")
    return wt


def _assert_nothing_landed(
    rig: Rig, wt: Path, *, main0: str, head0: str, count0: str
) -> None:
    assert rig.origin_ref("main") == main0, "origin/main moved"
    assert rig.origin_ref("gated") == rig.gated0, "origin/gated moved"
    assert rig.g(wt, "rev-parse", "HEAD") == head0, "HEAD moved (rebase/squash/amend)"
    assert rig.g(wt, "rev-list", "--count", "origin/main..HEAD") == count0, "squashed"
    assert rig.g(wt, "status", "--porcelain") == "", "the tree was left dirty"
    assert not (wt / ".ship-sha").exists()
    assert not rig.lockdir().exists()
    refs = rig.g(rig.origin, "for-each-ref", "--format=%(refname)")
    assert "refs/heads/ci/" not in refs, "a ci/ ref was pushed"


def test_checked_gate_only_gates_the_tree_and_lands_nothing(rig: Rig) -> None:
    wt = _stacked(rig, "go")
    main0 = rig.origin_ref("main")
    head0 = rig.g(wt, "rev-parse", "HEAD")
    tree0 = rig.g(wt, "rev-parse", "HEAD^{tree}")
    assert rig.g(wt, "rev-list", "--count", "origin/main..HEAD") == "2"

    rc, out = _run(rig, wt, "--checked", "--gate-only")

    assert rc == 0, out
    runs = (rig.lintdir / "go.runs").read_text(encoding="utf-8").count("run")
    assert runs == 2, out  # lint leg + selected-pytest leg, as --checked runs them
    assert "GATE_ONLY: GREEN" in out, out
    assert re.search(r"^\s*tree: " + tree0 + r"$", out, re.M), out
    assert re.search(r"^\s*targets: 1$", out, re.M), out  # the rig's selector stub
    assert re.search(r"^\s*gate: checked$", out, re.M), out
    assert "SHIP_STATUS: gated" in out, out
    for landing_step in ("shipping to main", "landed on main", "committing WIP"):
        assert landing_step not in out, out
    _assert_nothing_landed(rig, wt, main0=main0, head0=head0, count0="2")


def test_gate_only_gates_the_tree_as_is_without_rebasing_onto_a_moved_main(
    rig: Rig,
) -> None:
    """The evidence is the exact tree: a main that moved after the branch was
    cut is not merged or rebased in."""
    wt = _stacked(rig, "mv")
    head0 = rig.g(wt, "rev-parse", "HEAD")
    main1 = rig.race({"racer.txt": "r\n"})

    rc, out = _run(rig, wt, "--checked", "--gate-only")

    assert rc == 0, out
    assert rig.g(wt, "rev-parse", "HEAD") == head0, "gate-only rebased the branch"
    assert not (wt / "racer.txt").exists()
    assert rig.origin_ref("main") == main1
    assert re.search(r"^\s*tree: [0-9a-f]{40}$", out, re.M), out


@pytest.mark.parametrize(
    "dirty",
    ["tracked", "untracked", "claude-tracked"],
)
def test_gate_only_refuses_a_dirty_tree(rig: Rig, dirty: str) -> None:
    wt = _stacked(rig, "dirty")
    if dirty == "claude-tracked":
        (wt / ".claude").mkdir(exist_ok=True)
        (wt / ".claude" / "state.txt").write_text("v1\n", encoding="utf-8")
        rig.g(wt, "add", "-f", ".claude/state.txt")
        rig.g(wt, "commit", "-q", "-m", "state")
        (wt / ".claude" / "state.txt").write_text("v2\n", encoding="utf-8")
    elif dirty == "tracked":
        (wt / "dirty.txt").write_text("edited\n", encoding="utf-8")
    else:
        (wt / "stray.txt").write_text("stray\n", encoding="utf-8")
    main0 = rig.origin_ref("main")
    head0 = rig.g(wt, "rev-parse", "HEAD")
    status0 = rig.g(wt, "status", "--porcelain")
    assert status0

    rc, out = _run(rig, wt, "--checked", "--gate-only")

    assert rc != 0, out
    assert "uncommitted changes" in out and "--gate-only" in out, out
    assert "GATE_ONLY: GREEN" not in out
    assert not (rig.lintdir / "dirty.started").exists(), "the gate ran on a dirty tree"
    # Refusing means touching nothing: no WIP commit, the dirt stays as it was.
    assert rig.g(wt, "rev-parse", "HEAD") == head0
    assert rig.g(wt, "status", "--porcelain") == status0
    assert rig.origin_ref("main") == main0


def test_gate_only_red_gate_exits_non_zero(rig: Rig) -> None:
    wt = _stacked(rig, "red")
    main0 = rig.origin_ref("main")
    head0 = rig.g(wt, "rev-parse", "HEAD")

    rc, out = _run(rig, wt, "--checked", "--gate-only", PRECIS_FAKE_LINT_FAIL="1")

    assert rc != 0, out
    assert "GATE_ONLY: GREEN" not in out
    assert "SHIP_STATUS: gated" not in out
    _assert_nothing_landed(rig, wt, main0=main0, head0=head0, count0="2")


def test_gate_only_lint_leg_never_autofixes(rig: Rig) -> None:
    """ruff --fix/format would rewrite files and ship amends them into the
    commit; gate-only gates the tree it was given, so its lint is check-only."""
    wt = _stacked(rig, "nofix")
    env = _recording_env(rig)

    rc, out = _run(rig, wt, "--checked", "--gate-only", **env)

    assert rc == 0, out
    cmds = _gate_commands(rig)
    assert len(cmds) == 2, cmds
    assert "--fix" not in cmds[0], cmds[0]
    assert "uv run ruff format ." not in cmds[0], cmds[0]
    assert "uv run ruff check ." in cmds[0] and "ruff format --check ." in cmds[0]


def test_other_modes_keep_their_autofix_lint(rig: Rig) -> None:
    """The control: a plain --checked land is unchanged, autofix included."""
    wt = rig.worktree("plain", {"plain.txt": "p\n"})
    env = _recording_env(rig)

    rc, out = _run(rig, wt, "--checked", "-m", "chore(test): plain checked ship", **env)

    assert rc == 0, out
    assert "plain.txt" in rig.g(
        rig.primary, "ls-tree", "-r", "--name-only", "origin/main"
    )
    assert "GATE_ONLY" not in out and "SHIP_STATUS: gated" not in out
    assert _gate_commands(rig)[0].startswith(
        "uv run ruff check --fix . && uv run ruff format . && "
        "uv run ruff check . && uv run ruff format --check . && "
    )


def test_full_gate_only_runs_the_full_gate_and_lands_nothing(rig: Rig) -> None:
    wt = _stacked(rig, "full")
    main0 = rig.origin_ref("main")
    head0 = rig.g(wt, "rev-parse", "HEAD")
    tree0 = rig.g(wt, "rev-parse", "HEAD^{tree}")
    env = _recording_env(rig)

    rc, out = _run(rig, wt, "--full", "--gate-only", **env)

    assert rc == 0, out
    cmds = _gate_commands(rig)
    assert len(cmds) == 1, cmds  # the one full-suite gate leg
    assert "--fix" not in cmds[0] and "pytest" in cmds[0], cmds[0]
    assert "GATE_ONLY: GREEN" in out, out
    assert re.search(r"^\s*gate: full$", out, re.M), out
    assert re.search(r"^\s*tree: " + tree0 + r"$", out, re.M), out
    _assert_nothing_landed(rig, wt, main0=main0, head0=head0, count0="2")


def test_gate_only_accepts_a_harness_diff(rig: Rig) -> None:
    """A train tip often carries a harness change; the landing modes refuse it
    (it needs --remote) but gating it is not landing it."""
    wt = rig.worktree("harn", {"scripts/lib/harness-probe.sh": "# probe\n"})
    rc, out = _run(rig, wt, "--checked", "--gate-only")
    assert rc == 0, out
    assert "touches the landing harness" not in out
    assert "GATE_ONLY: GREEN" in out

    wt2 = rig.worktree("harn2", {"scripts/lib/harness-probe2.sh": "# probe\n"})
    rc2, out2 = _run(rig, wt2, "--checked", "-m", "chore(test): harness")
    assert rc2 != 0, out2
    assert "touches the landing harness" in out2  # the control: unchanged


@pytest.mark.parametrize(
    "flags",
    [
        ["--gate-only"],
        ["--quick", "--gate-only"],
        ["--checked", "--gate-only", "--remote"],
        ["--full", "--gate-only", "--remote"],
        ["--checked", "--gate-only", "--impacted"],
        ["--full", "--gate-only", "--release"],
        ["--full", "--gate-only", "--mutate"],
        # review-1 blocker 2: lint-only lane must never certify a full gate.
        ["--quick", "--full", "--gate-only"],
        ["--quick", "--checked", "--gate-only", "--full"],
    ],
)
def test_gate_only_refuses_combinations_that_cannot_stay_local(
    rig: Rig, flags: list[str]
) -> None:
    wt = rig.worktree("badflags", {"b.txt": "b\n"})
    rc, out = _run(rig, wt, *flags)
    assert rc == 2, out
    assert not (rig.lintdir / "badflags.started").exists()


def test_ship_wait_reads_a_gated_log_as_green(tmp_path: Path) -> None:
    """The coordinator waits on a train gate with scripts/ship-wait <log>."""
    log = tmp_path / "gate.log"
    log.write_text(
        "GATE_ONLY: GREEN\n  tree: " + "a" * 40 + "\nSHIP_STATUS: gated\n",
        encoding="utf-8",
    )
    repo = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, str(repo / "scripts" / "ship-wait"), str(log)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "gated" in proc.stdout


def test_quick_env_with_full_gate_only_is_refused(rig: Rig) -> None:
    """review-1 blocker 2 via the env spelling: PRECIS_SHIP_QUICK=1 is the
    lint-only lane, which must not print a full-suite verdict."""
    wt = _stacked(rig, "qenv")
    rc, out = _run(rig, wt, "--full", "--gate-only", PRECIS_SHIP_QUICK="1")
    assert rc == 2, out
    assert "GATE_ONLY: GREEN" not in out
    assert not (rig.lintdir / "qenv.started").exists()


def test_checked_env_runs_the_selection(rig: Rig) -> None:
    """review-1 should-fix 3: PRECIS_SHIP_CHECKED=1 alone (no --checked flag)
    must still run the impacted selection, not the full lane with targets: 0."""
    wt = _stacked(rig, "cenv")
    rc, out = _run(rig, wt, "--gate-only", PRECIS_SHIP_CHECKED="1")
    assert rc == 0, out
    assert re.search(r"^\s*gate: checked$", out, re.M), out
    assert re.search(r"^\s*targets: 1$", out, re.M), out
    runs = (rig.lintdir / "cenv.runs").read_text(encoding="utf-8").count("run")
    assert runs == 2, out


def test_quiet_mode_prints_the_verdict_block(rig: Rig) -> None:
    """review-1 blocker 1: the default (quiet) transcript goes to a log and
    only the epilogue reaches stdout; it must carry the whole verdict."""
    wt = _stacked(rig, "quiet")
    tree0 = rig.g(wt, "rev-parse", "HEAD^{tree}")
    head0 = rig.g(wt, "rev-parse", "HEAD")
    rc, out = _run(rig, wt, "--checked", "--gate-only", PRECIS_SHIP_VERBOSE="0")
    assert rc == 0, out
    assert "GATE_ONLY: GREEN" in out, out
    assert re.search(r"^\s*gate: checked$", out, re.M), out
    assert re.search(r"^\s*targets: 1$", out, re.M), out
    assert re.search(r"^\s*tree: " + tree0 + r"$", out, re.M), out
    assert re.search(r"^\s*head: " + head0 + r"$", out, re.M), out
    assert re.search(r"^\s*base: [0-9a-f]{40}$", out, re.M), out
    assert "\nSHIP_STATUS: gated" in out, out


def test_dirty_refusal_names_a_command_that_runs(rig: Rig) -> None:
    """review-1 should-fix 4: the next step must not be a bare --gate-only
    (which exits 2); it names the active gate flag."""
    wt = _stacked(rig, "hint")
    (wt / "stray.txt").write_text("x\n", encoding="utf-8")
    _, out = _run(rig, wt, "--checked", "--gate-only")
    assert "re-run scripts/ship --checked --gate-only" in out, out
    _, out_full = _run(rig, wt, "--full", "--gate-only")
    assert "re-run scripts/ship --full --gate-only" in out_full, out_full


def test_a_gate_that_writes_into_the_tree_voids_the_verdict(rig: Rig) -> None:
    """The post-gate check: a gate leg that leaves a file behind means the
    verdict no longer describes the tree handed in."""
    script = rig.root / "writing_gate.sh"
    script.write_text(
        '#!/usr/bin/env bash\necho x > "$PWD/gate-debris.txt"\n', encoding="utf-8"
    )
    wt = _stacked(rig, "debris")
    rc, out = _run(
        rig,
        wt,
        "--checked",
        "--gate-only",
        PRECIS_SHIP_TEST_GATE_CMD=f"{_BASH} {script}",
    )
    assert rc != 0, out
    assert "the gate changed the tree" in out, out
    assert "GATE_ONLY: GREEN" not in out and "SHIP_STATUS: gated" not in out


def test_await_reads_a_gated_run_as_success(rig: Rig) -> None:
    wt = _stacked(rig, "aw")
    state = rig.root / "ship.state"
    rc, out = _run(
        rig, wt, "--checked", "--gate-only", PRECIS_SHIP_STATE_FILE=str(state)
    )
    assert rc == 0, out
    assert "ship_status=SHIP_STATUS: gated" in state.read_text(encoding="utf-8")
    proc = subprocess.run(
        [_BASH, "scripts/ship", "--await", "--timeout", "8"],
        cwd=wt,
        env={**rig.env, "PRECIS_SHIP_STATE_FILE": str(state)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SHIP_STATUS: gated" in proc.stdout
