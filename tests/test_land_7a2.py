"""gr8888659 round 7a-2 — the factory lander's rules, one test (or more)
per item of COORD's addendum: (a) commit identity, (c) resumed state,
(d) executables, (e) deletion keyed to the land's own journal, (f) on-disk
bindings, (g) the case-insensitive lander-state paths."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from precis.workers import land_git
from precis.workers.job_types import _slice_ws, land_slice

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX git")

_IDENT = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t.invalid",
}


def _g(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, **_IDENT, "GIT_CONFIG_GLOBAL": os.devnull},
    ).stdout.strip()


class _Ctx:
    def __init__(self, params: dict[str, Any], job: int = 901) -> None:
        self.ref_id = job
        self.meta: dict[str, Any] = {"params": params}
        self.meta_set: dict[str, Any] = {}
        self.chunks: list[tuple[str, str]] = []
        self.failure: str | None = None
        self.status: str | None = None
        self.store: Any = None

    def set_meta(self, **kw: Any) -> None:
        self.meta_set.update(kw)

    def append_chunk(self, kind: str, text: str) -> None:
        self.chunks.append((kind, text))

    def record_failure(self, reason: str, **_kw: Any) -> None:
        self.failure = reason
        self.status = "failed"


@pytest.fixture
def ops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PRECIS_SLICE_OPS_DIR", str(tmp_path / "ops"))
    monkeypatch.setattr(land_slice, "_LAND_ENVS", {})
    monkeypatch.setattr(land_slice, "_LAND_HARNESS", {})
    return tmp_path / "ops"


# ── (a) commit identity ─────────────────────────────────────────────


def _merge_repo(tmp_path: Path, *, octopus: bool) -> tuple[Path, str, str]:
    """A tree at an admitted commit with a base tip merged in by "the
    lander" — or an octopus merge of a third line on top of both."""
    tree = tmp_path / "tree"
    tree.mkdir()
    _g(tree, "init", "-q", "-b", "main")
    (tree / "a.txt").write_text("base\n", encoding="utf-8")
    _g(tree, "add", "-A")
    _g(tree, "commit", "-q", "-m", "base")
    _g(tree, "checkout", "-q", "-b", "fix")
    (tree / "b.txt").write_text("fix\n", encoding="utf-8")
    _g(tree, "add", "-A")
    _g(tree, "commit", "-q", "-m", "fix")
    admitted = _g(tree, "rev-parse", "HEAD")
    _g(tree, "checkout", "-q", "main")
    (tree / "c.txt").write_text("sibling\n", encoding="utf-8")
    _g(tree, "add", "-A")
    _g(tree, "commit", "-q", "-m", "sibling")
    tip = _g(tree, "rev-parse", "HEAD")
    heads = [tip]
    if octopus:
        _g(tree, "checkout", "-q", "-b", "third", "main~1")
        (tree / "d.txt").write_text("third\n", encoding="utf-8")
        _g(tree, "add", "-A")
        _g(tree, "commit", "-q", "-m", "third")
        heads.append(_g(tree, "rev-parse", "HEAD"))
    _g(tree, "checkout", "-q", "fix")
    _g(tree, "merge", "-q", "--no-edit", *heads)
    return tree, admitted, tip


@pytest.mark.parametrize("octopus", [False, True])
def test_a_lander_merge_is_admitted_only_as_admitted_plus_tip(
    tmp_path: Path, ops: Path, octopus: bool
) -> None:
    """(a): the merge moves the admission only when ONE immutable read
    shows exactly two parents [admitted, tip] and the tree merge-tree
    computes; an octopus merge (a third parent) refuses."""
    tree, admitted, tip = _merge_repo(tmp_path, octopus=octopus)
    ctx = _Ctx({"todo_id": 42})
    ctx.meta[land_slice.LAND_START_KEY] = {"head": admitted, "ref": "t"}
    ok = land_slice._readmit_lander_merge(ctx, tree, tip)
    head = _g(tree, "rev-parse", "HEAD")
    if octopus:
        assert not ok
        assert ctx.meta[land_slice.LAND_START_KEY]["head"] == admitted
    else:
        assert ok
        assert ctx.meta[land_slice.LAND_START_KEY]["head"] == head


def test_a_lander_merge_with_a_changed_tree_is_not_admitted(
    tmp_path: Path, ops: Path
) -> None:
    """(a): right parents, wrong tree (content added to the merge commit)
    is not the integration of admitted + tip."""
    tree, admitted, tip = _merge_repo(tmp_path, octopus=False)
    (tree / "planted.txt").write_text("x\n", encoding="utf-8")
    _g(tree, "add", "-A")
    _g(tree, "commit", "-q", "--amend", "--no-edit")
    ctx = _Ctx({"todo_id": 42})
    ctx.meta[land_slice.LAND_START_KEY] = {"head": admitted, "ref": "t"}
    assert not land_slice._readmit_lander_merge(ctx, tree, tip)


@pytest.mark.parametrize("head", ["", "abc1234", "HEAD"])
def test_a_factory_cut_needs_the_full_reviewed_sha(
    tmp_path: Path, ops: Path, monkeypatch: pytest.MonkeyPatch, head: str
) -> None:
    """(a): no ref-tip fallback, no abbreviation git would expand."""
    monkeypatch.setattr(land_slice, "_pending_land_head", lambda store, todo: "")
    ctx = _Ctx({"todo_id": 42})
    with pytest.raises(_slice_ws.WorkspaceError, match="full reviewed sha"):
        land_slice._land_start(
            ctx,
            {"todo_id": 42, "head": head, "ref": "refs/factory/build/42/0"},
            42,
            tmp_path,
            "https://github.invalid/x.git",
            tmp_path,
        )


def test_an_unverified_release_tip_is_not_merged(
    tmp_path: Path, ops: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(a): the release sync merges only a tip the oracle (or the mirror)
    verified; a fetched tip GitHub does not serve is skipped, HEAD stays."""
    tree, admitted, tip = _merge_repo(tmp_path, octopus=False)
    _g(tree, "reset", "-q", "--hard", admitted)
    _g(tree, "update-ref", "refs/remotes/origin/release/r7", tip)
    monkeypatch.setattr(land_slice, "_fetch_onto", lambda tree, onto: True)
    monkeypatch.setattr(land_slice, "_oracle_tip", lambda onto: "f" * 40)
    ctx = _Ctx({"todo_id": 42})
    ctx.meta[land_slice.LAND_START_KEY] = {"head": admitted, "ref": "t"}
    out = land_slice._sync_release(ctx, tree, "release/r7", 42, "lane")
    assert out == land_slice.SYNC_LEFT
    assert "not verified" in ctx.meta_set["release_sync"]
    assert _g(tree, "rev-parse", "HEAD") == admitted


# ── (c) resumed state ───────────────────────────────────────────────


def test_a_symlinked_resumed_log_refuses_the_recovery(
    tmp_path: Path, ops: Path
) -> None:
    """(c): a saved handle whose log reaches the candidate tree through a
    symlink under ops — or names a tree path — is not read; the land
    fails attempt-free."""
    tree = tmp_path / "tree"
    (tree / "scratch").mkdir(parents=True)
    run = ops / "td42" / ("a" * 32)
    run.mkdir(parents=True)
    (run / "log").symlink_to(tree / "scratch" / "land_slice.log")
    assert land_slice._foreign_evidence({"log": str(run / "log")})
    linked = ops / "td42" / "linked"
    linked.symlink_to(tree / "scratch")
    assert land_slice._foreign_evidence({"exit_file": str(linked / "exit")})
    assert land_slice._foreign_evidence({"log": str(tree / "scratch" / "x.log")})
    assert land_slice._foreign_evidence({"exit_file": "relative/exit"})
    assert not land_slice._foreign_evidence({"log": str(ops / "td42" / "b" / "log")})
    assert not land_slice._foreign_evidence({"log": "", "exit_file": ""})


# ── (d) executables ─────────────────────────────────────────────────


def test_a_dot_in_path_never_resolves_a_tree_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(d): with ``.`` (or an empty or relative entry) on PATH and a
    ``./gh`` in the cwd, the land's fixed PATH never finds it."""
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\ntouch pwned\n", encoding="utf-8")
    gh.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    path = os.pathsep.join([".", "", "rel/bin", "/usr/bin", "/bin"])
    fixed = land_git.fixed_path(path)
    assert all(os.path.isabs(e) for e in fixed.split(os.pathsep))
    found = land_git.trusted_exe("gh", path)
    assert found is None or Path(found).resolve() != gh.resolve()


# ── (e) deletion keyed to the journal ───────────────────────────────


def test_cleanup_leaves_a_same_named_dir_volume_and_ref_it_did_not_journal(
    tmp_path: Path, ops: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(e), rule (iv) narrowed: a land folder, compose project and attempt
    ref with EXACTLY the names this land would make — but absent from its
    journal — are left alone by the success cleanup; the journaled ones
    go, the ref only at its recorded sha."""
    monkeypatch.setenv("PRECIS_SLICE_ROOT", str(tmp_path))
    root = tmp_path
    tree = _slice_ws.attempt_dir(root, 42, 901, _slice_ws.ROLE_LAND)
    tree.mkdir(parents=True)
    (tree / "keep.txt").write_text("not ours\n", encoding="utf-8")
    dropped: list[Path] = []
    evicted: list[str] = []
    gits: list[list[str]] = []

    def fake_drop(t: Path, *, notes: list[str] | None = None) -> bool:
        dropped.append(t)
        return True

    def fake_evict(p: str, *, volumes: bool) -> bool:
        evicted.append(p)
        return True

    monkeypatch.setattr(_slice_ws, "drop", fake_drop)
    monkeypatch.setattr(land_slice, "_evict_stack", fake_evict)

    def fake_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        gits.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(land_slice, "_git", fake_git)
    journal = land_slice._journal_path(42, 901)
    notes = land_slice._cleanup(tree, "slice/42", 42, None, journal=journal)
    assert dropped == [] and evicted == []
    assert not any(a[:2] == ["update-ref", "-d"] for a in gits)
    assert tree.is_dir() and (tree / "keep.txt").exists()
    assert any("not in this land's journal" in n for n in notes)
    # now the same names, journaled at creation: they go
    sha = "1" * 40
    land_slice._journal_add(journal, "folder", str(tree))
    land_slice._journal_add(
        journal, "compose", land_slice._slice_stacks.project_for_tree(tree)
    )
    land_slice._journal_add(journal, "ref", "refs/factory/build/42/0", sha=sha)
    land_slice._cleanup(tree, "slice/42", 42, None, journal=journal)
    assert dropped == [tree]
    assert ["update-ref", "-d", "refs/factory/build/42/0", sha] in gits


def test_a_symlinked_journal_names_nothing(tmp_path: Path, ops: Path) -> None:
    """(c, e): a journal reached through a symlink is not the lander's."""
    elsewhere = tmp_path / "planted.jsonl"
    elsewhere.write_text('{"kind": "folder", "id": "/x"}\n', encoding="utf-8")
    journal = land_slice._journal_path(42, 902)
    assert journal is not None
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.symlink_to(elsewhere)
    assert not land_slice._journal_has(journal, "folder", "/x")


# ── (f) bindings survive a restart ──────────────────────────────────


def test_a_restart_keeps_the_harness_and_env_bindings(
    tmp_path: Path, ops: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(f): the tree -> harness / environment bindings are lander-owned
    state on disk: a worker that lost its memory (a restart) finds them,
    and a binding whose target is not complete is not trusted."""
    tree = tmp_path / "slice-td42-land-j901"
    tree.mkdir()
    sha = "2" * 40
    harness = ops / land_slice.LAND_HARNESS_DIR / sha
    (harness / "scripts").mkdir(parents=True)
    (harness / land_slice.LAND_HARNESS_READY).write_text(sha + "\n", encoding="utf-8")
    env = land_slice.land_envs_root() / sha
    env.mkdir(parents=True)
    (env / land_slice.LAND_ENV_READY).write_text(sha + "\n", encoding="utf-8")
    land_slice._bind("harness", tree, harness)
    land_slice._bind("env", tree, env)
    # the restart: memory gone
    monkeypatch.setattr(land_slice, "_LAND_ENVS", {})
    monkeypatch.setattr(land_slice, "_LAND_HARNESS", {})
    assert land_slice._harness_home(tree) == harness
    assert land_slice._bound_env_for(tree / "sub") == env
    # an incomplete target (its ready marker gone) is not trusted
    monkeypatch.setattr(land_slice, "_LAND_HARNESS", {})
    (harness / land_slice.LAND_HARNESS_READY).unlink()
    assert land_slice._harness_home(tree) is None


def test_the_selector_needs_a_verified_harness(
    tmp_path: Path, ops: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(d4): with no main harness bound (memory or disk), the poll-time
    selector never runs the candidate's own scripts/test."""
    tree = tmp_path / "tree"
    (tree / "scripts").mkdir(parents=True)
    marker = tmp_path / "ran"
    (tree / "scripts" / "test").write_text(
        f"#!/bin/sh\n# --select-stdin\ntouch {marker}\n", encoding="utf-8"
    )
    (tree / "scripts" / "test").chmod(0o755)
    sha = "3" * 40
    monkeypatch.setattr(land_slice, "_head_of", lambda t: sha)
    assert land_slice._selector_stdout(tree, 10, admitted=sha) is None
    assert not marker.exists()


# ── (g) case-insensitive lander-state paths ─────────────────────────


@pytest.mark.parametrize(
    "path", ["Scratch/land_slice.exit", "SCRATCH/Land_Verify_alone.log"]
)
def test_a_differently_cased_lander_state_path_refuses(
    tmp_path: Path, ops: Path, path: str
) -> None:
    """(g): ``:(icase)scratch`` — a tracked ``Scratch/land_slice.exit``
    refuses like ``scratch/land_slice.exit`` (case-insensitive file systems
    resolve both to the same file)."""
    tree = tmp_path / "tree"
    tree.mkdir()
    _g(tree, "init", "-q", "-b", "main")
    (tree / path).parent.mkdir(parents=True, exist_ok=True)
    (tree / path).write_text("0\n", encoding="utf-8")
    _g(tree, "add", "-f", "-A")
    _g(tree, "commit", "-q", "-m", "planted")
    dirt = land_slice._unclean_paths(tree)
    assert dirt is not None
    assert any("tracked lander-state path" in d for d in dirt), dirt


def test_land_env_points_ship_at_the_landers_own_git_config(
    tmp_path: Path, ops: Path
) -> None:
    """H4: every factory land child (ship's scrub-env included) is told the
    LANDER'S trusted hardening list — this worker's own package copy —
    and land_env's own pairs are that list, whatever a candidate tree
    holds."""
    env = land_slice.land_env()
    assert Path(env["PRECIS_LAND_GIT_CONFIG"]) == land_git.LAND_GIT_CONFIG_FILE
    pairs = {
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
        for i in range(int(env["GIT_CONFIG_COUNT"]))
    }
    assert set(land_git.land_git_config()) <= pairs
