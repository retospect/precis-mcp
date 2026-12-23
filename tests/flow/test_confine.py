"""Unit tests for bubblewrap confinement and the cross-account hop."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypedDict

import pytest

from precis.flow import confine
from precis.flow import host as host_mod
from precis.flow.confine import BwrapHost, bwrap_args
from precis.utils import run_as


def test_bwrap_args_writable_tree() -> None:
    home = Path("/home/sessions")
    tree = Path("/home/sessions/precis-slices/flow/step-1234abcd")
    args = bwrap_args(home, tree, writable=True)
    assert "--share-net" in args
    assert not any(".ssh" in arg for arg in args)
    assert ["--bind", str(tree), str(tree)] == args[
        args.index("--bind") : args.index("--bind") + 3
    ]
    assert args[args.index("--chdir") + 1] == str(tree)


def test_bwrap_args_read_only_tree() -> None:
    home = Path("/home/sessions")
    tree = Path("/home/sessions/precis-slices/flow/step-1234abcd")
    args = bwrap_args(home, tree, writable=False)
    start = args.index(str(tree)) - 1
    assert args[start : start + 3] == ["--ro-bind", str(tree), str(tree)]
    assert args[args.index("--chdir") + 1] == str(tree)


def test_bwrap_args_home_tmpfs_precedes_home_binds() -> None:
    home = Path("/home/sessions")
    tree = Path("/home/sessions/precis-slices/flow/step-1234abcd")
    args = bwrap_args(home, tree, writable=False)
    tmpfs = args.index(str(home))
    home_paths = [
        home / ".local",
        home / ".local/share/uv",
        home / ".cache/uv",
        home / ".claude",
        home / ".claude.json",
        home / ".codex",
    ]
    for path in home_paths:
        assert args.index(str(path)) > tmpfs
    assert args.index(str(tree)) > tmpfs
    assert args.index("--tmpfs") < tmpfs


class WrapCall(TypedDict):
    argv: list[str]
    account: str | None
    env: dict[str, str] | None
    cwd: Path | None


class ProcessCall(TypedDict):
    argv: list[str]
    cwd: Path
    timeout_s: float
    env: Mapping[str, str] | None
    stdin: str | None
    tick: Callable[[], bool] | None
    kill: Callable[[int, int], None] | None


@dataclass
class Harness:
    host: BwrapHost
    root: Path
    wraps: list[WrapCall] = field(default_factory=list)
    processes: list[ProcessCall] = field(default_factory=list)
    signals: list[tuple[int, int]] = field(default_factory=list)


def _harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Harness:
    home = tmp_path / "home"
    vendor = tmp_path / "vendor"
    wraps: list[WrapCall] = []
    processes: list[ProcessCall] = []
    signals: list[tuple[int, int]] = []

    monkeypatch.setattr(run_as, "account_home", lambda account: str(home))
    monkeypatch.setattr(run_as, "vendor_root", lambda account: vendor)

    def fake_wrap(
        argv: list[str],
        account: str | None,
        env: dict[str, str] | None = None,
        *,
        cwd: Path | None = None,
    ) -> tuple[list[str], dict[str, str]]:
        wraps.append({"argv": list(argv), "account": account, "env": env, "cwd": cwd})
        return ["wrapped", *argv], {"PATH": "x"}

    def fake_run_process(
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout_s: float,
        env: Mapping[str, str] | None = None,
        stdin: str | None = None,
        tick: Callable[[], bool] | None = None,
        kill: Callable[[int, int], None] | None = None,
    ) -> host_mod.Ran:
        seen: ProcessCall = {
            "argv": list(argv),
            "cwd": cwd,
            "timeout_s": timeout_s,
            "env": env,
            "stdin": stdin,
            "tick": tick,
            "kill": kill,
        }
        processes.append(seen)
        return host_mod.Ran(0, "done", "")

    monkeypatch.setattr(run_as, "wrap", fake_wrap)
    monkeypatch.setattr(host_mod, "run_process", fake_run_process)
    monkeypatch.setattr(
        confine.os, "killpg", lambda pgid, sig: signals.append((pgid, sig))
    )
    made = BwrapHost("sessions")
    return Harness(made, vendor / "flow", wraps, processes, signals)


def test_no_start_asks_the_hop_for_a_working_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    harness = _harness(monkeypatch, tmp_path)
    tree = harness.host.workdir("step")
    harness.host.run(["git", "status"], cwd=tree, timeout_s=3)
    harness.host.confined(["true"], cwd=tree, writable=False, timeout_s=3)
    kill = harness.processes[-1]["kill"]
    assert kill is not None
    kill(123, 15)
    harness.host.remove(tree)
    assert len(harness.wraps) == 5
    assert [call["cwd"] for call in harness.wraps] == [None] * 5
    assert [call["cwd"] for call in harness.processes] == [Path("/")] * 5


def test_run_gives_git_its_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    harness = _harness(monkeypatch, tmp_path)
    tree = tmp_path / "tree"
    ran = harness.host.run(["git", "status"], cwd=tree, timeout_s=3, stdin="input")
    assert ran.out == "done"
    assert harness.wraps[0]["argv"] == ["git", "-C", str(tree), "status"]
    harness.host.run(["test", "-x", "/bin/true"], cwd=tree, timeout_s=3)
    assert harness.wraps[1]["argv"] == ["test", "-x", "/bin/true"]
    process = harness.processes[0]
    assert process["argv"][0] == "wrapped"
    assert process["stdin"] == "input"
    assert process["timeout_s"] == 3


def test_confined_wraps_bubblewrap_and_passes_stdin_and_tick(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    harness = _harness(monkeypatch, tmp_path)
    tree = tmp_path / "tree"

    def tick() -> bool:
        return False

    harness.host.confined(
        ["claude", "-p"],
        cwd=tree,
        writable=True,
        timeout_s=4,
        stdin="prompt",
        tick=tick,
    )
    wrapped = harness.wraps[0]["argv"]
    assert wrapped[0] == "bwrap"
    separator = wrapped.index("--")
    assert wrapped[1:separator] == bwrap_args(harness.host.home, tree, writable=True)
    assert wrapped[separator + 1 :] == ["claude", "-p"]
    process = harness.processes[0]
    assert process["stdin"] == "prompt"
    assert process["tick"] is tick


def test_workdir_creates_unique_directories_below_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    harness = _harness(monkeypatch, tmp_path)
    names = iter(["aaaa1111", "bbbb2222"])
    monkeypatch.setattr(confine.secrets, "token_hex", lambda digits: next(names))
    first = harness.host.workdir("step")
    second = harness.host.workdir("step")
    assert first == harness.root / "step-aaaa1111"
    assert second == harness.root / "step-bbbb2222"
    argv = harness.wraps[0]["argv"]
    assert argv[:3] == ["python3", "-I", "-c"]
    assert "os.makedirs" in argv[3] and "mode=0o700" in argv[3]
    assert argv[4:] == [str(first)]


def test_workdir_raises_when_the_account_cannot_create_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    harness = _harness(monkeypatch, tmp_path)
    monkeypatch.setattr(
        host_mod, "run_process", lambda *a, **k: host_mod.Ran(1, "", "sudo: no")
    )
    with pytest.raises(OSError, match="sudo: no"):
        harness.host.workdir("step")


def test_remove_refuses_a_path_outside_the_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    harness = _harness(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="not a flow work directory"):
        harness.host.remove(tmp_path / "elsewhere")
    assert harness.wraps == []


def test_remove_deletes_below_the_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    harness = _harness(monkeypatch, tmp_path)
    target = harness.root / "step-aaaa1111"
    harness.host.remove(target)
    argv = harness.wraps[0]["argv"]
    assert "shutil.rmtree" in argv[3] and "ignore_errors=True" in argv[3]
    assert argv[4:] == [str(target)]


def test_kill_signals_the_group_directly_and_through_the_hop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    harness = _harness(monkeypatch, tmp_path)
    harness.host.run(["git", "status"], cwd=tmp_path, timeout_s=3)
    kill = harness.processes[0]["kill"]
    assert kill is not None
    kill(123, 9)
    assert harness.signals == [(123, 9)]
    assert harness.wraps[-1]["argv"] == ["kill", "-9", "--", "-123"]

    def gone(pgid: int, sig: int) -> None:
        raise ProcessLookupError(pgid)

    monkeypatch.setattr(confine.os, "killpg", gone)
    kill(123, 15)
    assert harness.wraps[-1]["argv"] == ["kill", "-15", "--", "-123"]
