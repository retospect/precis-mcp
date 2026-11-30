"""The image build context leaves out the per-checkout trees (gr696402).

``docker/Dockerfile`` builds from the repo root and its ``dev`` stage runs
``COPY . /app``, so everything ``.dockerignore`` does not name is sent to the
builder. In a checkout that hosts worktrees, ``.claude/worktrees/`` holds one
full copy of the repo per session: ``scripts/build-image precis-dev`` run from
such a checkout sent over 300 GB of context and was killed after 40 minutes.
``scratch/`` is each tree's dev-loop scratch dir, unbounded in the same way.

No build stage needs either one. Tests and gates read them through the
worktree bind mount (``precis-dev``) or the ``git archive`` sync
(``precis-gate``), never from the baked ``/app``.
"""

from __future__ import annotations

from fnmatch import fnmatch
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _rules() -> list[str]:
    """``.dockerignore`` patterns in file order, comments and blanks dropped,
    without the leading and trailing ``/`` Docker ignores."""
    lines = (REPO / ".dockerignore").read_text(encoding="utf-8").splitlines()
    return [
        rule.strip("/") if not rule.startswith("!") else "!" + rule[1:].strip("/")
        for rule in (line.strip() for line in lines)
        if rule and not rule.startswith("#")
    ]


@pytest.mark.parametrize("name", [".claude", "scratch"])
def test_build_context_excludes_per_checkout_dir(name: str) -> None:
    rules = _rules()
    assert name in rules, (
        f".dockerignore has no `{name}/` entry, so the image build context "
        f"carries all of {name}/"
    )
    # Docker applies the last matching rule, so a later `!` rule under the
    # directory would send part of it after all.
    readded = [
        rule
        for rule in rules
        if rule.startswith("!") and fnmatch(name, rule[1:].split("/")[0])
    ]
    assert not readded, f".dockerignore re-includes part of {name}/: {readded}"


def _part_match(parts: tuple[str, ...], pattern: tuple[str, ...]) -> bool:
    """``pattern`` against ``parts`` the way Docker matches one rule: one
    pattern segment per path segment, ``**`` standing for any number."""
    if not pattern:
        return not parts
    if pattern[0] == "**":
        return any(_part_match(parts[i:], pattern[1:]) for i in range(len(parts) + 1))
    return (
        bool(parts)
        and fnmatch(parts[0], pattern[0])
        and _part_match(parts[1:], pattern[1:])
    )


def _sent(path: str) -> bool:
    """Whether the build context carries ``path``: the last rule that matches
    the path or one of its parent directories decides, a ``!`` rule sends."""
    parts = tuple(path.split("/"))
    sent = True
    for rule in _rules():
        keep = rule.startswith("!")
        pattern = tuple(rule.lstrip("!").split("/"))
        if any(_part_match(parts[:n], pattern) for n in range(1, len(parts) + 1)):
            sent = keep
    return sent


@pytest.mark.parametrize(
    "path",
    [
        "deploy/.vault-pass",
        "deploy/inventory/hosts.yml",
        "deploy/inventory/group_vars/all/vault.yml",
        "deploy/inventory/.git/config",
        "deploy/inventory.plain-20261123/hosts.yml",
        "deploy/inventory.plain-20261123/group_vars/all/vault.yml",
        "deploy/inventory.bak/host_vars/maple.yml",
        "deploy/.overlay-stage-1/hosts.yml",
        "docker/.vault-pass",
    ],
)
def test_build_context_leaves_out_the_private_overlay(path: str) -> None:
    """gr787149: the ``dev`` stage's ``COPY . /app`` baked the live overlay,
    a decrypted copy of it and the vault password into the gate image."""
    assert not _sent(path), f".dockerignore sends {path} to the image builder"


@pytest.mark.parametrize(
    "path",
    [
        ".scratch/dump.sql",
        ".scratch_probe.py",
        ".precis-preflight",
        ".precis-test-schema-1234.sql",
        ".test-hang-stacks/stacks.txt",
    ],
)
def test_build_context_leaves_out_test_run_leftovers(path: str) -> None:
    """gr815620: a build from a checkout where tests ran baked preflight
    stamps, schema dumps, hang stacks and dotfile scratch into the gate
    image's ``COPY . /app`` layer."""
    assert not _sent(path), f".dockerignore sends {path} to the image builder"


@pytest.mark.parametrize(
    "path",
    [
        "deploy/inventory.example/hosts.yml",
        "deploy/inventory.example/group_vars/all/vault.yml.example",
        "deploy/roles/precis_worker/tasks/main.yml",
        "src/precis/__init__.py",
    ],
)
def test_build_context_keeps_the_tracked_tree(path: str) -> None:
    assert _sent(path), f".dockerignore drops {path} from the image builder"
