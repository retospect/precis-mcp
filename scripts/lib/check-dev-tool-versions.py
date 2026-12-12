"""scripts/lib/check-dev-tool-versions.py — verify installed dev tools match uv.lock, git floor, ripgrep pin, and sshd.

Run as the last step of the ``precis-dev`` image build (both as the final
``RUN`` instruction in ``docker/Dockerfile``'s ``dev`` stage and as a
post-build verification step in ``scripts/build-image`` before retagging).
Fails nonzero if any of ``pytest``, ``ruff``, ``mypy``, or ``shellcheck-py``
is missing or differs from the version pinned in ``uv.lock``, if the
caller-supplied ``git --version`` string (via ``--git-version`` or
``DEV_TOOL_GIT_VERSION``) is missing, unreadable, or below ``MIN_GIT_VERSION``
(``2.43.0``, the oldest git across production workers), if the caller-supplied
``rg --version`` string (via ``--rg-version`` or ``DEV_TOOL_RG_VERSION``) is
missing, unreadable, or differs from ``PINNED_RG_VERSION`` (``15.2.0``; minimum
``15.0.0`` for root ``.rgignore`` lookup with a path argument), or if the
caller-supplied ``sshd -V`` string (via ``--sshd-version`` or
``DEV_TOOL_SSHD_VERSION``) is missing or unreadable.

Uses Python 3.12+ stdlib only (``packaging`` normalises PEP 440 versions when
available, falling back to stripped strings) and spawns no subprocesses, so it
runs cleanly in any venv without extra dependencies or process-launch sites.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tomllib
from collections.abc import Callable
from importlib import metadata
from pathlib import Path

DEV_TOOLS: tuple[str, ...] = ("pytest", "ruff", "mypy", "shellcheck-py")
MIN_GIT_VERSION: tuple[int, int, int] = (2, 43, 0)
MIN_RG_VERSION: tuple[int, int, int] = (15, 0, 0)
PINNED_RG_VERSION: tuple[int, int, int] = (15, 2, 0)
DEFAULT_LOCK = Path(__file__).resolve().parents[2] / "uv.lock"


def _canonical_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _public_version(version: str) -> str:
    try:
        from packaging.version import InvalidVersion, Version

        try:
            return Version(version).public
        except InvalidVersion:
            return version.strip()
    except ImportError:
        return version.strip()


def locked_tool_versions(lock_text: str) -> dict[str, set[str]]:
    """Map canonical package name -> set of public versions in ``uv.lock``."""
    data = tomllib.loads(lock_text)
    versions: dict[str, set[str]] = {}
    for pkg in data.get("package", []):
        if "version" not in pkg or "name" not in pkg:
            continue
        name = _canonical_name(str(pkg["name"]))
        versions.setdefault(name, set()).add(_public_version(str(pkg["version"])))
    return versions


def installed_tool_version(name: str) -> str | None:
    """Public version of an installed distribution, or ``None`` if absent."""
    try:
        return _public_version(metadata.version(name))
    except metadata.PackageNotFoundError:
        return None


def check_versions(
    lock_text: str,
    installed: Callable[[str], str | None] | None = None,
    tools: tuple[str, ...] = DEV_TOOLS,
) -> tuple[list[str], dict[str, str]]:
    """Return ``(mismatches, verified)`` for ``tools`` against ``lock_text``."""
    lookup = installed or installed_tool_version
    locked = locked_tool_versions(lock_text)
    mismatches: list[str] = []
    verified: dict[str, str] = {}
    for name in tools:
        canon = _canonical_name(name)
        want = locked.get(canon, set())
        if not want:
            mismatches.append(f"{name}: missing from uv.lock")
            continue
        have = lookup(name)
        if have is None:
            mismatches.append(
                f"{name}: not installed (uv.lock expects {' | '.join(sorted(want))})"
            )
            continue
        have_norm = _public_version(have)
        if have_norm not in want:
            mismatches.append(
                f"{name}: installed {have_norm} != uv.lock {' | '.join(sorted(want))}"
            )
            continue
        verified[name] = have_norm
    return mismatches, verified


def _format_version_tuple(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


def parse_git_version(output: str) -> tuple[int, int, int] | None:
    """Parse ``git --version`` output (or bare ``X.Y[.Z]``) into ``(major, minor, patch)``."""
    match = re.search(r"\bgit\s+version\s+(\d+)\.(\d+)(?:\.(\d+))?", output)
    if match:
        return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))
    bare = re.fullmatch(r"\s*(\d+)\.(\d+)(?:\.(\d+))?\s*", output)
    if bare:
        return (int(bare.group(1)), int(bare.group(2)), int(bare.group(3) or 0))
    return None


def check_git_version(
    git_version: str | tuple[int, int, int] | None,
    min_version: tuple[int, int, int] = MIN_GIT_VERSION,
) -> tuple[list[str], str | None]:
    """Return ``(mismatches, verified_version)`` for ``git >= min_version``.

    Accepts the caller-supplied ``git --version`` string (or an already parsed
    ``(major, minor, patch)`` tuple) so this module never launches a subprocess.
    """
    floor = _format_version_tuple(min_version)
    have = (
        parse_git_version(git_version) if isinstance(git_version, str) else git_version
    )
    if have is None:
        return (
            [f"git: not installed or version unreadable (minimum {floor})"],
            None,
        )
    have_str = _format_version_tuple(have)
    if have < min_version:
        return ([f"git: installed {have_str} < minimum {floor}"], None)
    return ([], have_str)


def parse_rg_version(output: str) -> tuple[int, int, int] | None:
    """Parse ``rg --version`` output (or bare ``X.Y.Z``) into ``(major, minor, patch)``."""
    match = re.search(r"\bripgrep\s+(\d+)\.(\d+)\.(\d+)\b", output)
    if match:
        return (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    bare = re.fullmatch(r"\s*(\d+)\.(\d+)\.(\d+)\s*", output)
    if bare:
        return (int(bare.group(1)), int(bare.group(2)), int(bare.group(3)))
    return None


def check_rg_version(
    rg_version: str | tuple[int, int, int] | None,
    pinned_version: tuple[int, int, int] = PINNED_RG_VERSION,
) -> tuple[list[str], str | None]:
    """Return ``(mismatches, verified_version)`` for ``rg == pinned_version``.

    Accepts the caller-supplied ``rg --version`` string (or an already parsed
    ``(major, minor, patch)`` tuple) so this module never launches a subprocess.
    """
    want = _format_version_tuple(pinned_version)
    have = parse_rg_version(rg_version) if isinstance(rg_version, str) else rg_version
    if have is None:
        return (
            [f"rg: not installed or version unreadable (expected {want})"],
            None,
        )
    have_str = _format_version_tuple(have)
    if have != pinned_version:
        return ([f"rg: installed {have_str} != pinned {want}"], None)
    return ([], have_str)


def parse_sshd_version(output: str) -> str | None:
    """Parse ``sshd -V`` output into its ``OpenSSH_X.Y[pZ]`` release token."""
    match = re.search(r"\bOpenSSH_(\d+\.\d+(?:p\d+)?)\b", output)
    if match:
        return match.group(0)
    return None


def check_sshd_version(sshd_version: str | None) -> tuple[list[str], str | None]:
    """Return ``(mismatches, verified_version)`` for caller-supplied ``sshd -V``.

    Accepts the caller-supplied ``sshd -V`` string so this module never
    launches a subprocess.
    """
    have = parse_sshd_version(sshd_version) if isinstance(sshd_version, str) else None
    if have is None:
        return (["sshd: not installed or version unreadable"], None)
    return ([], have)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="check-dev-tool-versions.py",
        description=(
            "Verify installed dev tools match uv.lock and caller-supplied "
            "git --version / rg --version / sshd -V meet requirements."
        ),
    )
    parser.add_argument(
        "lock",
        nargs="?",
        default=None,
        help="Path to uv.lock, or '-' to read from stdin (default: repo uv.lock).",
    )
    parser.add_argument(
        "--git-version",
        default=None,
        help=(
            "Output of `git --version` (or bare X.Y.Z); falls back to "
            "DEV_TOOL_GIT_VERSION env var."
        ),
    )
    parser.add_argument(
        "--rg-version",
        default=None,
        help=(
            "Output of `rg --version` (or bare X.Y.Z); falls back to "
            "DEV_TOOL_RG_VERSION env var."
        ),
    )
    parser.add_argument(
        "--sshd-version",
        default=None,
        help=(
            "Output of `sshd -V` (stderr redirected); falls back to "
            "DEV_TOOL_SSHD_VERSION env var."
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    ns = _parse_args(argv)
    if ns.lock is None:
        lock_text = DEFAULT_LOCK.read_text(encoding="utf-8")
    elif ns.lock == "-":
        lock_text = sys.stdin.read()
    else:
        lock_text = Path(ns.lock).read_text(encoding="utf-8")

    raw_git = (
        ns.git_version
        if ns.git_version is not None
        else os.environ.get("DEV_TOOL_GIT_VERSION")
    )
    raw_rg = (
        ns.rg_version
        if ns.rg_version is not None
        else os.environ.get("DEV_TOOL_RG_VERSION")
    )
    raw_sshd = (
        ns.sshd_version
        if ns.sshd_version is not None
        else os.environ.get("DEV_TOOL_SSHD_VERSION")
    )
    tool_mismatches, verified = check_versions(lock_text)
    git_mismatches, git_ver = check_git_version(raw_git)
    rg_mismatches, rg_ver = check_rg_version(raw_rg)
    sshd_mismatches, sshd_ver = check_sshd_version(raw_sshd)
    mismatches = tool_mismatches + git_mismatches + rg_mismatches + sshd_mismatches
    if mismatches:
        print(
            "ERR: dev-tool version check failed: " + "; ".join(mismatches),
            file=sys.stderr,
        )
        return 1
    assert git_ver is not None
    assert rg_ver is not None
    assert sshd_ver is not None
    summary = ", ".join(
        [
            *(f"{name} {verified[name]}" for name in DEV_TOOLS),
            f"git {git_ver}",
            f"rg {rg_ver}",
            f"sshd {sshd_ver}",
        ]
    )
    print(f"dev-tool versions match uv.lock: {summary}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
