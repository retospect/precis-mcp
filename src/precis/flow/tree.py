"""The runner's git work: clone, read the session's diff, commit and push."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from precis.flow.host import Host


class GitError(RuntimeError):
    """A git command of the runner failed."""


@dataclass(frozen=True, slots=True)
class Change:
    path: str
    status: str  # "A", "M" or "D"


def git(host: Host, cwd: Path, *args: str, timeout_s: float = 120.0) -> str:
    """Run one git command in ``cwd`` and return its standard output."""
    ran = host.run(
        [
            "git",
            "-c",
            "user.name=precis-flow",
            "-c",
            "user.email=flow@precis.invalid",
            *args,
        ],
        cwd=cwd,
        timeout_s=timeout_s,
    )
    if ran.rc != 0 or ran.stopped:
        state = f"stopped by {ran.stopped}" if ran.stopped else f"exit {ran.rc}"
        raise GitError(f"git {' '.join(args)} {state}: {ran.err[-400:]}")
    return ran.out.removesuffix("\n")


def clone(host: Host, source: str, commit: str, name: str) -> Path:
    """Clone ``source``, fetch chain refs and detach the checkout at ``commit``."""
    tree = host.workdir(name)
    try:
        git(host, tree.parent, "clone", "--quiet", source, str(tree))
        git(host, tree, "fetch", "--quiet", "origin", "+refs/cand/*:refs/cand/*")
        git(host, tree, "checkout", "--quiet", "--detach", commit)
    except GitError:
        host.remove(tree)
        raise
    return tree


def stage(host: Host, tree: Path, start: str) -> list[Change]:
    """Add every working-copy change and list what the index changes from ``start``."""
    git(host, tree, "add", "-A")
    out = git(host, tree, "diff", "--cached", "--no-renames", "--name-status", start)
    changes = []
    for line in out.splitlines():
        if not line:
            continue
        status, _, path = line.partition("\t")
        if path:
            changes.append(Change(path=path, status=status[:1]))
    return sorted(changes, key=lambda change: change.path)


def commit(host: Host, tree: Path, message: str) -> str:
    """Commit the index and return the new commit id."""
    git(host, tree, "commit", "--quiet", "-m", message)
    return git(host, tree, "rev-parse", "HEAD")


def push(host: Host, tree: Path, remote: str, commit: str, ref: str) -> None:
    """Create ``ref`` on ``remote`` at ``commit``; never replace an existing ref."""
    if not ref.startswith("refs/cand/"):
        raise ValueError("chain commits push only below refs/cand/")
    git(
        host,
        tree,
        "push",
        "--quiet",
        f"--force-with-lease={ref}:",
        remote,
        f"{commit}:{ref}",
    )


def diff(host: Host, tree: Path, old: str, new: str, paths: Sequence[str] = ()) -> str:
    """The diff between two commits, optionally limited to paths."""
    args = ["diff", old, new]
    if paths:
        args += ["--", *paths]
    return git(host, tree, *args)


def changed_since(host: Host, tree: Path, old: str, paths: Sequence[str]) -> list[str]:
    """The paths whose ``HEAD`` content differs from ``old`` or is missing there."""
    if not paths:
        return []
    out = git(host, tree, "diff", "--name-only", old, "HEAD", "--", *paths)
    changed = set(out.splitlines())
    return [path for path in paths if path in changed]


def restore(host: Host, tree: Path, commit: str, paths: Sequence[str]) -> None:
    """Put ``paths`` in the working copy back to their content at ``commit``."""
    if paths:
        git(host, tree, "checkout", "--quiet", commit, "--", *paths)
