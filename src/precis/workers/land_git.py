"""The land's ONE hardened git environment (gr8888659 rule ii, round 7a-2).

The configuration list lives in ``precis/data/land-git-config.txt`` and
is read by every lander: the factory (:mod:`land_slice` through
:func:`harden_env` and :func:`trusted_args`, and
:data:`precis.workers.factory_git_mirror.TRUSTED_ARGS`), the session land
(``scripts/fleet-wave``, which reads the same file) and
``scripts/lib/scrub-env.sh``. Every git a land starts runs with git's system
and global config off, system attributes off, and each listed key forced
(``-c`` or a ``GIT_CONFIG_COUNT`` entry): no hooks, no fsmonitor program,
no global attributes file, no ``ext::`` transport.

Every reader takes the LANDER'S trusted copy (round 7a-2 H4): this module
reads the worker's own package, fleet-wave its own coordinator checkout,
and scrub-env.sh the absolute ``PRECIS_LAND_GIT_CONFIG`` the lander sets
(:func:`precis.workers.job_types.land_slice.land_env`) — never the copy in
a candidate tree, which is a land-boundary path besides.

``GIT_CONFIG_COUNT`` entries sit at command scope, overridden by an
explicit ``git -c`` (so a caller's ``-c user.*`` still wins over the
identity given here) and appended to, never replaced, by the credential
wiring that follows (:func:`precis.workers.factory_git.git_auth_env`).
"""

from __future__ import annotations

import os
from functools import cache
from pathlib import Path

#: The shared list (``key=value`` per line, ``#`` comments).
LAND_GIT_CONFIG_FILE = (
    Path(__file__).resolve().parent.parent / "data" / "land-git-config.txt"
)


@cache
def land_git_config() -> tuple[tuple[str, str], ...]:
    """The ``(key, value)`` pairs of :data:`LAND_GIT_CONFIG_FILE`. Raises
    when the list is unreadable or empty: a land never runs git without
    it (fail closed)."""
    pairs: list[tuple[str, str]] = []
    for line in LAND_GIT_CONFIG_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"land-git-config: malformed line {line!r}")
        pairs.append((key.strip(), value.strip()))
    if not pairs:
        raise ValueError("land-git-config: the list is empty")
    return tuple(pairs)


def trusted_args() -> tuple[str, ...]:
    """``-c key=value`` for every listed pair, then ``--no-replace-objects``."""
    out: list[str] = []
    for key, value in land_git_config():
        out += ["-c", f"{key}={value}"]
    return (*out, "--no-replace-objects")


def harden_env(
    env: dict[str, str], *, extra: tuple[tuple[str, str], ...] = ()
) -> dict[str, str]:
    """``env`` with the land's git hardening: ``GIT_CONFIG_NOSYSTEM=1``,
    ``GIT_CONFIG_GLOBAL=/dev/null``, ``GIT_ATTR_NOSYSTEM=1``,
    ``GIT_NO_REPLACE_OBJECTS=1`` and every listed pair (then ``extra``,
    e.g. the git identity) as ``GIT_CONFIG_COUNT`` entries, appended after
    any already there. A new dict; ``env`` is not changed."""
    out = dict(env)
    out.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ATTR_NOSYSTEM="1",
        GIT_NO_REPLACE_OBJECTS="1",
    )
    try:
        n = int(out.get("GIT_CONFIG_COUNT", "0") or 0)
    except ValueError:
        n = 0
    for key, value in (*land_git_config(), *extra):
        out[f"GIT_CONFIG_KEY_{n}"] = key
        out[f"GIT_CONFIG_VALUE_{n}"] = value
        n += 1
    out["GIT_CONFIG_COUNT"] = str(n)
    return out


def fixed_path(path: str | None) -> str:
    """Rule (ii)/(d), round 7a-2: a land child's ``PATH`` — only ABSOLUTE,
    existing directories from ``path`` (an empty entry, ``.`` or any
    relative entry means "the cwd", which for a land child is the
    candidate tree), each once, in order."""
    seen: list[str] = []
    for entry in (path or os.defpath).split(os.pathsep):
        if (
            entry
            and os.path.isabs(entry)
            and os.path.isdir(entry)
            and entry not in seen
        ):
            seen.append(entry)
    return os.pathsep.join(seen)


def trusted_exe(name: str, path: str | None = None) -> str | None:
    """The ABSOLUTE path of executable ``name`` on :func:`fixed_path`
    (``path`` defaults to this process's PATH), else ``None`` — a land
    calls gh, git, uv and docker by this path, never by a name a
    candidate's ``./gh`` could answer."""
    import shutil

    found = shutil.which(name, path=fixed_path(path or os.environ.get("PATH")))
    return found if found and os.path.isabs(found) else None


__all__ = [
    "LAND_GIT_CONFIG_FILE",
    "fixed_path",
    "harden_env",
    "land_git_config",
    "trusted_args",
    "trusted_exe",
]
