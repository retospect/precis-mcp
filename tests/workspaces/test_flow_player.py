"""A workspace script builds the drilled hex chamber and states its
``evaluate`` outcome with no DB and no se (se-flow-kernel slice 4a §End to
end): the offline script step, run in a fresh interpreter that refuses the
server package, the DB driver and the store.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tests.workspaces import flow_chamber

_SRC = Path(__file__).resolve().parents[2] / "src"

#: What the script step may not reach (structure-workspaces §Core design
#: 7): the server package, the DB driver, the store.
_RUNNER = """
import importlib.abc, runpy, sys

BLOCKED = ("precis_se", "psycopg", "psycopg_pool", "precis.store")

class Blocked(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if any(name == b or name.startswith(b + ".") for b in BLOCKED):
            raise ImportError(f"offline script imported {name}")
        return None

sys.meta_path.insert(0, Blocked())
script, out_dir = sys.argv[1:3]
sys.argv = [script, out_dir]
runpy.run_path(script, run_name="__main__")
loaded = sorted(
    m for m in sys.modules
    if any(m == b or m.startswith(b + ".") for b in BLOCKED)
)
assert not loaded, loaded
print("offline ok")
"""


def _run_script_offline(out_dir: Path) -> None:
    """The fixture ``main.py`` in a fresh interpreter: the blocked imports
    raise, and no database coordinate reaches its environment."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PRECIS_", "PG", "DATABASE"))
    }
    env["PYTHONPATH"] = str(_SRC)
    proc = subprocess.run(
        [sys.executable, "-c", _RUNNER, flow_chamber.__file__, str(out_dir)],
        cwd=out_dir.parent,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "offline ok" in proc.stdout


def test_script_writes_the_run_with_no_db_and_no_se(tmp_path: Path) -> None:
    """Offline: the script step alone, and what it states."""
    out_dir = tmp_path / "out"
    _run_script_offline(out_dir)
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    (row,) = manifest["physics"]
    assert row["block"] == "c" and row["spec"]["inlet"].startswith("rect:")
    assert row["outcome"]["measures"]["breakthrough-fraction"] > 0.0
