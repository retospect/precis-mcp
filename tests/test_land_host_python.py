"""gr8888659 round 7 (rules i and ii): the host Python a land runs never
takes a module from the candidate tree, and the land-notify journal is
lander state outside every tree.

- ``round-lock.sh`` takes the release lifecycle lock with ``python3 -c
  'import fcntl'`` whose cwd is the candidate tree: a branch-committed
  ``fcntl.py`` there would shadow the real module without ``-I``.
- Every host ``python3 <script>`` / ``python3 -c`` in ship and its sourced
  libs runs isolated (``-I``).
- The land-notify journal (whose files a replay posts to PRODUCTION) lives
  in lander-owned storage, never ``<tree>/scratch/land-notify-pending``.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell libs")


def test_a_planted_fcntl_in_the_tree_never_runs_at_the_round_lock(
    tmp_path: Path,
) -> None:
    """FLEET (b): an ``fcntl.py`` in the candidate tree (the lock's cwd)
    shadows the real module unless the interpreter is isolated."""
    tree = tmp_path / "tree"
    tree.mkdir()
    marker = tmp_path / "shadow-ran"
    (tree / "fcntl.py").write_text(
        f"open({str(marker)!r}, 'w').close()\n"
        "LOCK_EX = LOCK_NB = 0\n"
        "def flock(*a):\n    pass\n",
        encoding="utf-8",
    )
    state = tmp_path / "state"
    state.mkdir()
    lib = REPO / "scripts" / "lib" / "round-lock.sh"
    out = subprocess.run(
        ["bash", "-c", f'. "{lib}"; acquire_round_lock && release_round_lock'],
        cwd=tree,
        env={**os.environ, "PRECIS_ROUND_STATE_ROOT": str(state)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert out.returncode == 0, out.stderr
    assert not marker.exists(), "a tree-planted fcntl.py ran at the round lock"


_HOST_PY = re.compile(r"(?<![\w/.-])python3\s+(?!-I\b)(\S+)")


@pytest.mark.parametrize(
    "rel",
    [
        "scripts/ship",
        "scripts/lib/round-lock.sh",
        "scripts/lib/git-network.sh",
    ],
)
def test_every_host_python_in_the_land_path_is_isolated(rel: str) -> None:
    """FLEET (b), rule (ii): no ``python3 <x>`` on a code line of ship or
    the libs it sources without ``-I`` (comments are prose)."""
    bad = []
    for n, line in enumerate((REPO / rel).read_text(encoding="utf-8").splitlines(), 1):
        code = line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""
        if _HOST_PY.search(code):
            bad.append(f"{rel}:{n}: {line.strip()}")
    assert bad == [], "\n".join(bad)


def _land_notify(home: Path, env_dir: str | None) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        f"land_notify_probe_{os.getpid()}", REPO / "scripts" / "lib" / "land_notify.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    old = dict(os.environ)
    try:
        os.environ["HOME"] = str(home)
        os.environ.pop("PRECIS_LAND_NOTIFY_PENDING", None)
        if env_dir is not None:
            os.environ["PRECIS_LAND_NOTIFY_PENDING"] = env_dir
        spec.loader.exec_module(mod)
    finally:
        os.environ.clear()
        os.environ.update(old)
    return mod


def test_the_land_notify_journal_lives_outside_every_tree(tmp_path: Path) -> None:
    """FLEET (a), rule (i): the journal a replay posts to production is
    lander state — the operator's state dir (or the named override), never
    a ``scratch/`` path inside a checkout a branch could commit to."""
    mod = _land_notify(tmp_path, None)
    pending = Path(mod.PENDING_DIR)
    assert pending == tmp_path / ".local" / "state" / "precis" / "land-notify-pending"
    assert not pending.is_relative_to(REPO)
    named = _land_notify(tmp_path, str(tmp_path / "elsewhere"))
    assert Path(named.PENDING_DIR) == tmp_path / "elsewhere"
    ship = (REPO / "scripts" / "ship").read_text(encoding="utf-8")
    code = [ln for ln in ship.splitlines() if not ln.lstrip().startswith("#")]
    assert not any("scratch/land-notify-pending" in ln for ln in code)
    assert any(
        "PRECIS_LAND_NOTIFY_PENDING:-$HOME/.local/state/precis/land-notify-pending"
        in ln
        for ln in code
    )
