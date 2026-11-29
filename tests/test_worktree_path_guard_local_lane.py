"""Lane-variable-name cases for the worktree path guard, kept apart from
``test_worktree_path_guard.py`` so the lane class there can change independently."""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path

import pytest

_HOOK = (
    Path(__file__).resolve().parents[1] / "scripts" / "hooks" / "guard-worktree-path.py"
)
_spec = importlib.util.spec_from_file_location("guard_worktree_path_local_lane", _HOOK)
assert _spec and _spec.loader
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

MAIN = "/repo"
WT = "/repo/.claude/worktrees/wt1"


def _git_stub(cwd, *args):
    return WT if args == ("rev-parse", "--show-toplevel") else f"{MAIN}/.git"


def _run(monkeypatch, capsys, path, *, env):
    """Run main() with both lane variables cleared, then ``env`` applied."""
    monkeypatch.delenv("PRECIS_LOCAL_LANE", raising=False)
    monkeypatch.delenv("PRECIS_CASTOR_LANE", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(_mod, "_git", _git_stub)
    monkeypatch.setattr(_mod, "evaluate", lambda *a, **k: None)
    payload = {"cwd": WT, "tool_name": "Edit", "tool_input": {"file_path": path}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    rc = _mod.main()
    out = capsys.readouterr().out
    return rc, (json.loads(out) if out.strip() else None)


def test_local_lane_denies_main_only_path(monkeypatch, capsys):
    rc, out = _run(
        monkeypatch, capsys, f"{MAIN}/src/new.py", env={"PRECIS_LOCAL_LANE": "1"}
    )
    assert rc == 0
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert "PRECIS_LOCAL_LANE" in hso["permissionDecisionReason"]
    assert WT in hso["permissionDecisionReason"]


def test_legacy_castor_lane_still_denies(monkeypatch, capsys):
    rc, out = _run(
        monkeypatch, capsys, f"{MAIN}/src/new.py", env={"PRECIS_CASTOR_LANE": "1"}
    )
    assert rc == 0
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    # The reason names the approved variable whichever one triggered it.
    assert "PRECIS_LOCAL_LANE" in hso["permissionDecisionReason"]


def test_no_lane_variable_is_normal_behavior(monkeypatch, capsys):
    rc, out = _run(monkeypatch, capsys, f"{MAIN}/src/new.py", env={})
    assert rc == 0 and out is None


@pytest.mark.parametrize("var", ["PRECIS_LOCAL_LANE", "PRECIS_CASTOR_LANE"])
def test_empty_lane_variable_is_off(monkeypatch, capsys, var):
    rc, out = _run(monkeypatch, capsys, f"{MAIN}/src/new.py", env={var: ""})
    assert rc == 0 and out is None


def test_local_lane_path_inside_tree_is_not_denied(monkeypatch, capsys):
    rc, out = _run(
        monkeypatch, capsys, f"{WT}/src/x.py", env={"PRECIS_LOCAL_LANE": "1"}
    )
    assert rc == 0 and out is None
