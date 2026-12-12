"""Sanctioned test launcher for ``uv run``-shebang scripts (gr8889115).

Inside the gate container, ``/opt/venv`` is writable; launching a ``uv run``
shebang script (or ``uv run`` itself) without ``UV_NO_SYNC=1`` can sync
``/opt/venv`` against ``uv.lock`` mid-suite under live xdist workers.

:func:`run_uv_script` builds the child environment from ``env`` (defaulting to
``os.environ``) and sets ``UV_NO_SYNC="1"`` last so caller entries cannot
override it. ``tests/conftest.py`` also sets ``os.environ["UV_NO_SYNC"] = "1"``
for the whole session and verifies the installed environment fingerprint at
session end via ``tests/_env_guard.py``.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from typing import Any


def build_uv_script_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a fresh child environment with ``UV_NO_SYNC="1"`` set last."""
    base = os.environ if env is None else env
    return {**base, "UV_NO_SYNC": "1"}


def run_uv_script(
    path: str | os.PathLike[str],
    *args: str | os.PathLike[str],
    env: Mapping[str, str] | None = None,
    **kw: Any,
) -> subprocess.CompletedProcess[Any]:
    """Run ``path`` with ``*args`` and ``UV_NO_SYNC=1`` forced in the child env."""
    cmd = [os.fspath(path), *(os.fspath(arg) for arg in args)]
    child_env = build_uv_script_env(env)
    return subprocess.run(cmd, env=child_env, **kw)
