"""Replay entry points use a synthetic journal and a recording transport."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest

from tests._script import load_script

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def notifier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    mod = load_script("land_notify", ROOT / "scripts/lib/land_notify.py")
    monkeypatch.setenv("PRECIS_LAND_NOTIFY", "1")
    sha, subject = "0123456789abcdef", "fix(example): sample (gr7, td8)"
    for label, calls in mod.payloads(sha, subject):
        assert mod._journal(tmp_path, sha, subject, label, calls) is not None
    return mod


@pytest.fixture
def transport(notifier: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Mock:
    runner = Mock(return_value=subprocess.CompletedProcess(["recorder"], 0, "", ""))
    transport = Mock(return_value=(["recorder"], runner))
    monkeypatch.setattr(notifier, "_transport", transport)
    return transport


def test_dry_replay_lists_files_without_opening_transport(
    notifier: ModuleType,
    transport: Mock,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = {p: p.read_bytes() for p in tmp_path.glob("*.json")}
    assert notifier.main(["--replay", "--pending-dir", str(tmp_path), "--dry-run"]) == 0
    transport.assert_not_called()
    assert {p: p.read_bytes() for p in tmp_path.glob("*.json")} == before
    lines = capsys.readouterr().out.splitlines()
    for handle, label in [("gr7", "auto_verify"), ("td8", "done")]:
        assert any(
            f"012345678-{handle}.json" in line and f"{handle} {label}" in line
            for line in lines
        )


def test_real_replay_posts_and_deletes_files(
    notifier: ModuleType, transport: Mock, tmp_path: Path
) -> None:
    assert notifier.main(["--replay", "--pending-dir", str(tmp_path)]) == 0
    transport.assert_called_once_with()
    _, runner = transport.return_value
    assert [call.args[0][2] for call in runner.call_args_list] == [
        "--comments-naming",
        "put",
        "--comments-naming",
        "put",
        "tag",
    ]
    assert list(tmp_path.glob("*.json")) == []


@pytest.mark.skipif(sys.platform == "win32", reason="scripts/ship requires POSIX")
def test_ship_replay_notes_refuses_dry_run(tmp_path: Path) -> None:
    result = subprocess.run(
        [str(ROOT / "scripts/ship"), "--replay-notes", "--dry-run"],
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "PRECIS_LAND_NOTIFY": "0"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 2
    assert "--dry-run" in result.stderr and "--replay-notes" in result.stderr
