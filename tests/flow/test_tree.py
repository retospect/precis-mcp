"""Integration tests for the runner's git operations in temporary repositories."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from precis.flow import tree
from precis.flow.host import LocalHost
from precis.flow.tree import GitError


@dataclass(frozen=True, slots=True)
class SourceRepo:
    root: Path
    path: Path
    base: str
    cand: str
    host: LocalHost


def run_git(cwd: Path, *args: str) -> str:
    """Run a fixture-setup git command inside a temporary repository."""
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=flow@precis.invalid",
            *args,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def write(root: Path, path: str, text: str) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


@pytest.fixture(scope="module")
def source(tmp_path_factory: pytest.TempPathFactory) -> SourceRepo:
    root = tmp_path_factory.mktemp("tree-repo")
    path = root / "source"
    path.mkdir()
    host = LocalHost(root=root)
    run_git(path, "init", "--quiet")
    write(path, "pkg/calc.py", "def value() -> int:\n    return 1\n")
    write(path, "tests/test_calc.py", "def test_value() -> None:\n    assert True\n")
    write(path, "pkg/renamed.txt", "before\n")
    write(path, ".gitignore", "ignored/\n*.log\n")
    run_git(path, "add", "-A")
    run_git(path, "commit", "--quiet", "-m", "base")
    base = run_git(path, "rev-parse", "HEAD")

    write(path, "pkg/calc.py", "def value() -> int:\n    return 2\n")
    write(path, "tests/test_calc.py", "def test_value() -> None:\n    assert 2 == 2\n")
    run_git(path, "add", "-A")
    run_git(path, "commit", "--quiet", "-m", "candidate-only")
    cand = run_git(path, "rev-parse", "HEAD")
    run_git(path, "update-ref", "refs/cand/only", cand)
    run_git(path, "reset", "--hard", "--quiet", base)
    return SourceRepo(root=root, path=path, base=base, cand=cand, host=host)


def clone_at(source: SourceRepo, commit: str, name: str) -> Path:
    return tree.clone(source.host, source.path.as_uri(), commit, name)


def test_clone_fetches_candidate_ref(source: SourceRepo) -> None:
    checkout = clone_at(source, source.cand, "clone")
    assert tree.git(source.host, checkout, "rev-parse", "HEAD") == source.cand
    assert "return 2" in (checkout / "pkg/calc.py").read_text(encoding="utf-8")


def test_clone_unknown_commit_leaves_no_directory(source: SourceRepo) -> None:
    before = {path.name for path in source.root.glob("bad-*")}
    with pytest.raises(GitError):
        tree.clone(source.host, source.path.as_uri(), "0" * 40, "bad")
    after = {path.name for path in source.root.glob("bad-*")}
    assert after == before


def test_stage_reports_add_modify_delete_rename_and_not_ignored(
    source: SourceRepo,
) -> None:
    checkout = clone_at(source, source.base, "stage")
    calc = checkout / "pkg/calc.py"
    calc.write_text(
        calc.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8"
    )
    (checkout / "tests/test_calc.py").rename(checkout / "tests/test_calc_renamed.py")
    write(checkout, "tests/test_new.py", "def test_new() -> None:\n    assert True\n")
    write(checkout, "ignored/local.txt", "local\n")
    write(checkout, "debug.log", "local\n")

    changes = tree.stage(source.host, checkout, source.base)

    assert [(change.path, change.status) for change in changes] == [
        ("pkg/calc.py", "M"),
        ("tests/test_calc.py", "D"),
        ("tests/test_calc_renamed.py", "A"),
        ("tests/test_new.py", "A"),
    ]
    assert "ignored/local.txt" not in [change.path for change in changes]
    assert "debug.log" not in [change.path for change in changes]


def test_commit_returns_head_and_empty_commit_raises(source: SourceRepo) -> None:
    checkout = clone_at(source, source.base, "commit")
    write(checkout, "tests/test_new.py", "def test_new() -> None:\n    assert True\n")
    tree.stage(source.host, checkout, source.base)

    made = tree.commit(source.host, checkout, "add a test")

    assert made == tree.git(source.host, checkout, "rev-parse", "HEAD")
    with pytest.raises(GitError):
        tree.commit(source.host, checkout, "nothing staged")


def test_push_creates_candidate_ref_but_never_replaces_it(source: SourceRepo) -> None:
    bare = source.root / "remote.git"
    run_git(source.root, "init", "--quiet", "--bare", str(bare))
    checkout = clone_at(source, source.base, "push")
    write(checkout, "pkg/new.py", "VALUE = 1\n")
    tree.stage(source.host, checkout, source.base)
    first = tree.commit(source.host, checkout, "first")

    tree.push(source.host, checkout, str(bare), first, "refs/cand/x/0")

    assert tree.git(source.host, bare, "rev-parse", "refs/cand/x/0") == first
    write(checkout, "pkg/new.py", "VALUE = 2\n")
    tree.stage(source.host, checkout, first)
    second = tree.commit(source.host, checkout, "second")
    with pytest.raises(GitError):
        tree.push(source.host, checkout, str(bare), second, "refs/cand/x/0")
    assert tree.git(source.host, bare, "rev-parse", "refs/cand/x/0") == first
    with pytest.raises(ValueError):
        tree.push(source.host, checkout, str(bare), second, "refs/heads/x")


def test_changed_since_and_restore_an_emptied_file(source: SourceRepo) -> None:
    checkout = clone_at(source, source.base, "restore")
    original = (checkout / "tests/test_calc.py").read_text(encoding="utf-8")
    (checkout / "tests/test_calc.py").write_text("", encoding="utf-8")
    (checkout / "pkg/calc.py").unlink()
    changes = tree.stage(source.host, checkout, source.base)
    tree.commit(source.host, checkout, "empty and delete")
    paths = ["pkg/calc.py", "tests/test_calc.py"]

    assert tree.changed_since(source.host, checkout, source.base, paths) == paths
    assert {change.status for change in changes} == {"D", "M"}

    tree.restore(source.host, checkout, source.base, ["tests/test_calc.py"])
    assert (checkout / "tests/test_calc.py").read_text(encoding="utf-8") == original
    assert not (checkout / "pkg/calc.py").exists()


def test_changed_since_empty_paths_runs_no_git(source: SourceRepo) -> None:
    assert tree.changed_since(source.host, source.path, source.base, []) == []


def test_diff_can_be_limited_to_paths(source: SourceRepo) -> None:
    limited = tree.diff(
        source.host, source.path, source.base, source.cand, paths=["pkg/calc.py"]
    )
    assert "return 2" in limited
    assert "tests/test_calc.py" not in limited
    full = tree.diff(source.host, source.path, source.base, source.cand)
    assert "tests/test_calc.py" in full
