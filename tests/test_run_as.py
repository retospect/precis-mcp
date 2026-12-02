"""gr562902: the lane CLI starts as a vendor account when one is configured.

``run_slice._launch(run_as=...)`` wraps the argv in non-interactive sudo
(``sudo -n -u <account>``, never root) with the environment cut down to PATH,
the vendor's HOME, LANG and the lane's allowlist; with nothing configured
the launch is exactly the unwrapped one.
"""

from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from precis.utils import run_as
from precis.workers.job_types import run_slice

pytestmark = [
    pytest.mark.timeout(30),
    pytest.mark.skipif(
        sys.platform == "win32", reason="the vendor hop uses POSIX sudo"
    ),
]


@pytest.fixture(autouse=True)
def _vendor_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_as, "account_home", lambda account: f"/home/{account}")
    run_as._presence.clear()


def test_account_comes_from_the_env_and_rejects_junk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(run_as.RUN_AS_ENV, raising=False)
    assert run_as.run_as_account() is None
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    assert run_as.run_as_account() == "agent"
    for bad in ("-u root", "a b", "root;id", "../x", "root"):
        monkeypatch.setenv(run_as.RUN_AS_ENV, bad)
        with pytest.raises(ValueError):
            run_as.run_as_account()


def test_wrap_is_the_identity_without_an_account() -> None:
    env = {"PATH": "/usr/bin", "HOME": "/home/coder"}
    assert run_as.wrap(["codex", "exec"], None, env) == (["codex", "exec"], env)


def test_wrap_builds_a_sudo_hop_to_the_vendor_only() -> None:
    env = {
        "PATH": "/home/coder/.local/bin:/opt/precis/venv/bin:/usr/bin",
        "HOME": "/home/coder",
        "LANG": "C.UTF-8",
        "PRECIS_MCP_TOKEN": "slice-token",
        "PRECIS_MCP_HTTP_PORT": "9911",
        "SSH_AUTH_SOCK": "/tmp/agent.sock",
        "DOCKER_HOST": "unix:///run/user/1000/docker.sock",
    }
    argv, outer = run_as.wrap(["codex", "exec", "x"], "agent", env)
    assert argv[:6] == [
        "/usr/bin/sudo",
        "-n",
        "-H",
        "-u",
        "agent",
        "--preserve-env=LANG,PATH,PRECIS_MCP_HTTP_PORT,PRECIS_MCP_TOKEN",
    ]
    assert "root" not in argv[:5]
    tail = argv[argv.index("--") + 1 :]
    assert tail == ["/home/agent/.local/bin/codex", "exec", "x"]
    # The token rides the environment, never argv.
    assert "slice-token" not in " ".join(argv)
    assert outer is not None
    assert outer["PRECIS_MCP_TOKEN"] == "slice-token"
    assert outer["PRECIS_MCP_HTTP_PORT"] == "9911"
    assert outer["PATH"] == f"/home/agent/.local/bin:{run_as.SYSTEM_PATH}"
    for dropped in ("SSH_AUTH_SOCK", "DOCKER_HOST", "HOME", "UV_CACHE_DIR"):
        assert dropped not in outer


def test_wrap_keeps_nothing_precis_but_the_lanes_names() -> None:
    """The env handed in is the lane's allowlisted one; the hop adds none."""
    env = {
        "PATH": "/usr/bin",
        "HOME": "/home/coder",
        "PRECIS_FACTORY": "on",
        "PRECIS_DATABASE_URL": "worker-only",
        "UV_CACHE_DIR": "/worker/cache",
    }
    argv, outer = run_as.wrap(["codex"], "agent", env)
    assert outer is not None
    assert set(outer) == {"PATH", "PRECIS_FACTORY"}
    assert "PRECIS_DATABASE_URL" not in argv


def test_probe_default_env_is_path_and_lang_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_DATABASE_URL", "postgresql://secret")
    monkeypatch.setenv("LANG", "C.UTF-8")
    _argv, outer = run_as.wrap(
        ["/home/agent/.local/bin/devin", "auth", "status"], "agent"
    )
    assert outer is not None
    assert set(outer) <= {"PATH", "LANG"}


def _launch_capture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **kw: Any
) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def fake_popen(cmd: list[str], **popen_kw: Any) -> Any:
        seen["cmd"] = cmd
        seen["env"] = popen_kw["env"]
        return types.SimpleNamespace(pid=99)

    monkeypatch.setattr(run_slice.subprocess, "Popen", fake_popen)
    run_slice._launch(
        ["codex", "exec"],
        cwd=tmp_path,
        stdin=None,
        log=tmp_path / "log",
        exit_file=tmp_path / "exit",
        env={"PATH": "/usr/bin", "HOME": "/home/coder", "PRECIS_MCP_TOKEN": "t"},
        **kw,
    )
    return seen


def test_launch_without_run_as_is_the_plain_argv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = _launch_capture(monkeypatch, tmp_path)
    assert seen["cmd"][-2:] == ["codex", "exec"]
    assert "sudo" not in seen["cmd"]
    assert seen["env"]["HOME"] == "/home/coder"


def test_launch_with_run_as_starts_the_cli_as_the_vendor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = _launch_capture(monkeypatch, tmp_path, run_as="agent")
    cmd = seen["cmd"]
    sh_tail = cmd[cmd.index("/usr/bin/sudo") :]
    assert sh_tail[:5] == ["/usr/bin/sudo", "-n", "-H", "-u", "agent"]
    assert sh_tail[-2:] == ["/home/agent/.local/bin/codex", "exec"]
    assert "-D" in sh_tail
    assert seen["env"]["PRECIS_MCP_TOKEN"] == "t"
    assert "HOME" not in seen["env"]
    assert seen["env"]["RS_LOG"].endswith("log")


def test_launch_with_run_as_goes_through_spawn_wrapped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[Any, ...]] = []

    def fake_spawn(*a: Any, **k: Any) -> int:
        calls.append((a, k))
        return 5

    monkeypatch.setattr(run_slice.admission, "spawn", fake_spawn)
    run_slice._launch(
        ["devin", "-p"],
        cwd=tmp_path,
        stdin=None,
        log=tmp_path / "l",
        exit_file=tmp_path / "e",
        env={"PATH": "/usr/bin", "HOME": "/home/coder"},
        store=types.SimpleNamespace(pool=object()),
        run_as="agent",
    )
    ((args, kwargs),) = calls
    assert args[4][:5] == ["/usr/bin/sudo", "-n", "-H", "-u", "agent"]
    assert "HOME" not in kwargs["env"]


def test_login_probe_runs_as_the_vendor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> Any:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="Logged in", stderr="")

    monkeypatch.setattr(run_as.subprocess, "run", fake_run)
    from precis.workers.job_types import _slice_adapters

    _slice_adapters.devin_auth_status("devin")
    assert seen[0][:5] == ["/usr/bin/sudo", "-n", "-H", "-u", "agent"]
    assert seen[0][-3:] == ["/home/agent/.local/bin/devin", "auth", "status"]


def test_binary_probe_asks_the_vendor_not_this_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(run_as.RUN_AS_ENV, raising=False)
    assert run_as.binary_present("/nonexistent/devin") is None
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> Any:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(run_as.subprocess, "run", fake_run)
    assert run_as.binary_present("/home/agent/.local/bin/devin") is True
    assert seen[0][-3:] == [
        run_as._binary("test", "agent"),
        "-x",
        "/home/agent/.local/bin/devin",
    ]
    assert run_slice._devin_bin_ok("/home/agent/.local/bin/devin") is True


def _eperm(*_a: Any) -> None:
    raise PermissionError(1, "Operation not permitted")


def test_signal_hops_as_the_vendor_when_killpg_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    monkeypatch.setattr(run_as.os, "killpg", _eperm)
    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> Any:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(run_as.subprocess, "run", fake_run)
    run_slice._signal_group(4242, 15)
    assert seen[0][:5] == ["/usr/bin/sudo", "-n", "-H", "-u", "agent"]
    assert seen[0][-4:] == [run_as._binary("kill", "agent"), "-15", "--", "-4242"]


def test_signal_hops_even_when_the_direct_killpg_reports_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """kill(2) succeeds once ANY member took the signal, and a wrapped group
    always holds the worker-owned wrapper shell: a direct "success" never
    proves the root sudo or the vendor CLI got it, so the hop must still go
    out (the regression behind review td769880's finding 1)."""
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    direct: list[tuple[int, int]] = []
    monkeypatch.setattr(
        run_as.os, "killpg", lambda pgid, sig: direct.append((pgid, sig))
    )
    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> Any:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(run_as.subprocess, "run", fake_run)
    run_slice._signal_group(4242, 15)
    assert direct == [(4242, 15)]
    assert seen[0][-4:] == [run_as._binary("kill", "agent"), "-15", "--", "-4242"]


def test_a_delivered_direct_signal_forgives_the_vendors_eperm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unwrapped group (a land launch, or one cut before the account
    was configured) is the direct killpg's: the vendor's own EPERM answers
    "no vendor-owned member", which the delivered direct signal covered —
    that hop must not raise."""
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    monkeypatch.setattr(run_as.os, "killpg", lambda pgid, sig: None)
    monkeypatch.setattr(
        run_as.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 1, "", "kill: (-4242): Operation not permitted"
        ),
    )
    run_slice._signal_group(4242, 15)


def test_a_delivered_direct_signal_still_fails_on_a_refused_hop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wrapped group mixes the worker's wrapper shell with the vendor
    CLI: a direct "success" only ever proves the shell took the signal, so
    a refused hop — sudo's refusal names no member — must raise, or a
    settle proceeds while the vendor CLI still runs (review td769880)."""
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    monkeypatch.setattr(run_as.os, "killpg", lambda pgid, sig: None)
    monkeypatch.setattr(
        run_as.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 1, "", "sudo: a password is required"
        ),
    )
    with pytest.raises(PermissionError):
        run_as.signal_group(4242, 9, "agent")


def test_signal_hop_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung or missing sudo proves nothing about the vendor's members:
    it is a refusal whether the direct killpg landed or not."""

    def hung(cmd: list[str], **kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd, 10)

    monkeypatch.setattr(run_as.subprocess, "run", hung)
    monkeypatch.setattr(run_as.os, "killpg", _eperm)
    with pytest.raises(PermissionError):
        run_as.signal_group(4242, 9, "agent")
    monkeypatch.setattr(run_as.os, "killpg", lambda pgid, sig: None)
    with pytest.raises(PermissionError):
        run_as.signal_group(4242, 9, "agent")


def test_signal_hop_reports_a_gone_group_and_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(run_as.os, "killpg", _eperm)
    for err, exc in (
        ("kill: (-4242): No such process", ProcessLookupError),
        ("sudo: a password is required", PermissionError),
    ):
        monkeypatch.setattr(
            run_as.subprocess,
            "run",
            lambda cmd, err=err, **kw: subprocess.CompletedProcess(cmd, 1, "", err),
        )
        with pytest.raises(exc):
            run_as.signal_group(4242, 9, "agent")


def test_signal_hop_esrch_after_a_delivered_direct_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The vendor's ESRCH is the group's real end: the members the direct
    signal reached are already gone, so nothing remains to signal."""
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    monkeypatch.setattr(run_as.os, "killpg", lambda pgid, sig: None)
    monkeypatch.setattr(
        run_as.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 1, "", "kill: (-4242): No such process"
        ),
    )
    run_slice._signal_group(4242, 15)


def test_signal_without_an_account_keeps_the_eperm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(run_as.RUN_AS_ENV, raising=False)
    monkeypatch.setattr(run_as.os, "killpg", _eperm)
    with pytest.raises(PermissionError):
        run_slice._signal_group(4242, 15)


def test_group_alive_eperm_with_run_as_asks_the_vendor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(run_as.os, "killpg", _eperm)
    monkeypatch.setattr(run_slice.os, "getpgid", lambda p: 1)
    seen: list[list[str]] = []
    answer: dict[str, Any] = {"rc": 0, "err": ""}

    def fake_run(cmd: list[str], **kw: Any) -> Any:
        seen.append(cmd)
        return subprocess.CompletedProcess(
            cmd, answer["rc"], stdout="", stderr=answer["err"]
        )

    monkeypatch.setattr(run_as.subprocess, "run", fake_run)
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    assert run_slice._group_alive(4242) is True
    assert seen[0][-4:] == [run_as._binary("kill", "agent"), "-0", "--", "-4242"]
    # Only the vendor's own ESRCH reads as gone: a sudo refusal and the
    # vendor's EPERM on foreign members leave live members unproven, so
    # the group counts as alive (review td769880 — a refusal after EPERM
    # must never pass as "gone" while vendor processes still run).
    answer.update(rc=1, err="kill: (-4242): No such process")
    assert run_slice._group_alive(4242) is False
    answer.update(err="sudo: a password is required")
    assert run_slice._group_alive(4242) is True
    answer.update(err="kill: (-4242): Operation not permitted")
    assert run_slice._group_alive(4242) is True
    monkeypatch.delenv(run_as.RUN_AS_ENV)
    assert run_slice._group_alive(4242) is False


def test_runbook_lists_every_hop_command() -> None:
    runbook = Path("docs/runbooks/dark-factory-arming.md").read_text(encoding="utf-8")
    rule = next(
        line
        for line in runbook.splitlines()
        if line.lstrip().startswith("coder SLICE_HOST=(agent)")
    )
    commands = rule.split("SETENV: ", 1)[1].split(", ")
    assert all(command.startswith("/") for command in commands)
    assert {Path(command).name for command in commands} == (
        run_as.SYSTEM_COMMANDS | run_as.VENDOR_COMMANDS
    )
    for command in commands:
        argv, _ = run_as.wrap([Path(command).name], "agent")
        assert Path(argv[-1]).name == Path(command).name


def test_vendor_git_spawn_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Slice Git and private-index plumbing share one spawn boundary."""
    import ast

    from precis.workers.job_types import _slice_park, _slice_ws

    def is_git_argv(node: ast.AST) -> bool:
        return (
            isinstance(node, (ast.List, ast.Tuple))
            and bool(node.elts)
            and isinstance(node.elts[0], ast.Constant)
            and isinstance(node.elts[0].value, str)
            and Path(node.elts[0].value).name == "git"
        )

    for module in (run_slice, _slice_park, _slice_ws):
        assert module.__file__ is not None
        path = Path(module.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in (
            node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
        ):
            if module is _slice_ws and function.name in {
                "maintain_hub",
                "_ops_git",
                "_fetch_via_ops",
            }:
                # Their runtime guards require worker-owned repositories.
                continue
            if module is run_slice and function.name in {"_git", "_patch_id"}:
                # _patch_id is a stdin filter, not repository plumbing:
                # the plain subprocess keeps the caller's full environment
                # (review td769880). _git IS the boundary.
                continue
            nodes = list(ast.walk(function))
            git_variables = {
                target.id
                for node in nodes
                if isinstance(node, ast.Assign) and is_git_argv(node.value)
                for target in node.targets
                if isinstance(target, ast.Name)
            }
            for call in (node for node in nodes if isinstance(node, ast.Call)):
                if not call.args or not isinstance(call.func, ast.Attribute):
                    continue
                if call.func.attr not in {
                    "run",
                    "Popen",
                    "check_output",
                    "check_call",
                    "_run",
                }:
                    continue
                argument = call.args[0]
                if is_git_argv(argument) or (
                    isinstance(argument, ast.Name) and argument.id in git_variables
                ):
                    pytest.fail(
                        f"{path.name}:{call.lineno}: Git bypasses the slice wrapper"
                    )

    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    monkeypatch.setattr(run_as, "vendor_root", lambda _: tmp_path / "vendor")
    cwd = tmp_path / "vendor" / "slice-td1-j2"
    seen: list[tuple[list[str], Any]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(run_as.subprocess, "run", fake_run)
    run_slice._git(["status", "--porcelain"], cwd)
    argv, kwargs = seen[0]
    assert argv[:5] == ["/usr/bin/sudo", "-n", "-H", "-u", "agent"]
    assert argv[argv.index("--") + 2 : argv.index("--") + 4] == ["-C", str(cwd)]
    assert kwargs["cwd"] is None
    with pytest.raises(PermissionError):
        run_slice._git(["-C", str(cwd), "status"], tmp_path)


def test_vendor_clone_round_trips_work_by_bundle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Exercise real Git on both sides with a simulated sudo transport."""
    from precis.workers.job_types import _slice_ws

    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    monkeypatch.setattr(run_as, "vendor_root", lambda _: tmp_path / "vendor")
    real_wrap = run_as.wrap
    hops: list[list[str]] = []

    def simulate(
        argv: list[str],
        account: str | None,
        env: dict[str, str] | None = None,
        *,
        cwd: Path | None = None,
    ) -> tuple[list[str], dict[str, str] | None]:
        cmd, clean = real_wrap(argv, account, env, cwd=cwd)
        if account is None:
            return cmd, clean
        hops.append(argv)
        return cmd[cmd.index("--") + 1 :], clean

    monkeypatch.setattr(run_as, "wrap", simulate)
    root = tmp_path / "worker"
    root.mkdir()

    def git(cwd: Path, *args: str) -> str:
        done = run_slice._git(list(args), cwd)
        assert done.returncode == 0, done.stderr
        return str(done.stdout).strip()

    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Factory Test")
    git(root, "config", "user.email", "test@example.com")
    (root / "tracked.txt").write_text("base\n", encoding="utf-8")
    git(root, "add", "tracked.txt")
    git(root, "commit", "-qm", "base")
    hub = _slice_ws.ensure_hub(root)
    git(hub, "fetch", str(root), "refs/heads/main:refs/heads/main")

    tree = _slice_ws.attempt_dir(root, 1, 2)
    # The test uses the same UID for both sides. All clone Git still travels
    # through the simulated vendor transport and begins outside the worker.
    _slice_ws.cut(hub, tree, base="main", branch="slice/1")
    assert tree.is_relative_to(tmp_path / "vendor")
    (tree / "tracked.txt").write_text("committed\n", encoding="utf-8")
    git(tree, "add", "tracked.txt")
    git(tree, "commit", "-qm", "fix(test): update tracked file")
    real_head = git(tree, "rev-parse", "HEAD")
    (tree / "tracked.txt").write_text("parked\n", encoding="utf-8")
    pushed = _slice_ws.finalize(
        tree,
        1,
        2,
        hub=hub,
        base="main",
        start_sha=None,
        reason="test",
        branch="slice/1",
    )
    assert pushed.state == _slice_ws.PUSHED, pushed.note
    assert pushed.head == real_head
    assert pushed.wip
    assert git(hub, "show", f"{pushed.ref}:tracked.txt") == "parked"
    assert any("unbundle" in argv for argv in hops)
    assert any("create" in argv and "bundle" in argv for argv in hops)

    (root / "new-base.txt").write_text("new base\n", encoding="utf-8")
    git(root, "add", "new-base.txt")
    git(root, "commit", "-qm", "advance base")
    git(hub, "fetch", str(root), "refs/heads/main:refs/heads/main")

    continued = _slice_ws.resolve_start(hub, 1)
    assert continued is not None
    next_tree = _slice_ws.attempt_dir(root, 1, 3)
    assert (
        _slice_ws.cut(
            hub,
            next_tree,
            base="main",
            branch="slice/1",
            start=continued,
        )
        == pushed.sha
    )
    assert run_as.read_file(next_tree / "tracked.txt") == "parked\n"
    assert git(next_tree, "rev-parse", "origin/main") == git(root, "rev-parse", "HEAD")
    rebased = _slice_ws.rebase_start(next_tree, base="main")
    assert rebased is not None and rebased.sha is not None
    assert run_as.read_file(next_tree / "new-base.txt") == "new base\n"
    link = next_tree / "planted-link"
    link.symlink_to(root / "tracked.txt")
    with pytest.raises(OSError, match="vendor operation failed"):
        run_as.read_file(link)


def _vendor_cut_rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """The simulated vendor transport of the round-trip test: worker
    checkout plus hub, all clone Git through the stripped hop. ``hops``
    records every argv the vendor side ran."""
    from precis.workers.job_types import _slice_ws

    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    monkeypatch.setattr(run_as, "vendor_root", lambda _: tmp_path / "vendor")
    real_wrap = run_as.wrap
    hops: list[list[str]] = []

    def simulate(
        argv: list[str],
        account: str | None,
        env: dict[str, str] | None = None,
        *,
        cwd: Path | None = None,
    ) -> tuple[list[str], dict[str, str] | None]:
        cmd, clean = real_wrap(argv, account, env, cwd=cwd)
        if account is None:
            return cmd, clean
        hops.append(argv)
        return cmd[cmd.index("--") + 1 :], clean

    monkeypatch.setattr(run_as, "wrap", simulate)
    root = tmp_path / "worker"
    root.mkdir()

    def git(cwd: Path, *args: str) -> str:
        done = run_slice._git(list(args), cwd)
        assert done.returncode == 0, done.stderr
        return str(done.stdout).strip()

    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Factory Test")
    git(root, "config", "user.email", "test@example.com")
    (root / "tracked.txt").write_text("base\n", encoding="utf-8")
    git(root, "add", "tracked.txt")
    git(root, "commit", "-qm", "base")
    hub = _slice_ws.ensure_hub(root)
    git(hub, "fetch", str(root), "refs/heads/main:refs/heads/main")
    return _slice_ws, root, hub, hops


def test_vendor_cut_refuses_a_moved_cache_ref(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The base cache and the fresh clone are vendor-owned: a ref a
    vendor process moved between the worker's transfer and the worker's
    re-read must fail the cut, not stand in for the hub's tip or the
    recorded release head (review td769880). The tampered rev-parse
    stands in for the moved ref."""
    _slice_ws, root, hub, _hops = _vendor_cut_rig(monkeypatch, tmp_path)
    real_ws_git = _slice_ws._git

    def moved(ref_prefix: str) -> Any:
        def fake(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
            proc = real_ws_git(args, cwd)
            if args[:2] == ["rev-parse", "--verify"] and args[-1].startswith(
                ref_prefix
            ):
                return subprocess.CompletedProcess(proc.args, 0, "f" * 40 + "\n", "")
            return proc

        return fake

    tree = _slice_ws.attempt_dir(root, 1, 2)
    monkeypatch.setattr(_slice_ws, "_git", moved("refs/remotes/origin/"))
    with pytest.raises(_slice_ws.WorkspaceError, match="vendor cache"):
        _slice_ws.cut(hub, tree, base="main", branch="slice/1")
    assert not tree.exists()

    monkeypatch.setattr(_slice_ws, "_git", moved("refs/factory/resolver/"))
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()
    with pytest.raises(_slice_ws.WorkspaceError, match="pinned release head"):
        _slice_ws.cut(hub, tree, base="main", branch="slice/1", release_head=head)
    assert not tree.exists()


def test_vendor_resolver_cut_installs_the_pinned_head_by_bundle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A resolver attempt under ``PRECIS_RUN_AS``: the recorded release
    head reaches the vendor clone in the worker's bundle and is installed
    as the ref the resolver brief names — never fetched from the
    vendor-owned origin, which could substitute it (review td769880)."""
    _slice_ws, root, hub, hops = _vendor_cut_rig(monkeypatch, tmp_path)

    def git(cwd: Path, *args: str) -> str:
        done = run_slice._git(list(args), cwd)
        assert done.returncode == 0, done.stderr
        return str(done.stdout).strip()

    git(root, "checkout", "-q", "-b", "release-work")
    (root / "fix.txt").write_text("fix\n", encoding="utf-8")
    git(root, "add", "fix.txt")
    git(root, "commit", "-qm", "release fix")
    head = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "main")
    git(hub, "fetch", str(root), "refs/heads/release-work:refs/heads/release/r7")
    base = git(hub, "rev-parse", "refs/heads/main")
    hops.clear()

    tree = _slice_ws.attempt_dir(root, 1, 2)
    assert (
        _slice_ws.cut(hub, tree, base="main", branch="slice/1", release_head=head)
        == base
    )
    pinned = f"refs/factory/resolver/{head}"
    assert git(tree, "rev-parse", f"{pinned}^{{commit}}") == head
    git(tree, "cat-file", "-e", f"{head}^{{commit}}")
    assert not any("fetch" in argv for argv in hops)


def test_vendor_file_read_refuses_symlink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    monkeypatch.setattr(run_as, "vendor_root", lambda _: tmp_path)
    target = tmp_path / "worker.txt"
    target.write_text("private", encoding="utf-8")
    link = tmp_path / "vendor.txt"
    link.symlink_to(target)

    def refuse(
        account: str,
        code: str,
        *args: str,
        stdin: str | None = None,
    ) -> str:
        assert account == "agent"
        assert "O_NOFOLLOW" in code
        assert args[0] == str(link)
        raise OSError("symlink refused")

    monkeypatch.setattr(run_as, "python_call", refuse)
    with pytest.raises(OSError, match="symlink refused"):
        run_as.read_file(link)


def test_vendor_file_ops_carry_the_root_bound(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Each hop receives the slice root, and writes open each parent safely."""
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    monkeypatch.setattr(run_as, "vendor_root", lambda _: tmp_path)
    monkeypatch.setattr(run_as, "account_home", lambda account: str(tmp_path))
    seen: list[tuple[str, tuple[str, ...]]] = []

    def capture(
        account: str,
        code: str,
        *args: str,
        stdin: str | None = None,
    ) -> str:
        seen.append((code, args))
        return ""

    monkeypatch.setattr(run_as, "python_call", capture)
    tree = tmp_path / "vendor" / "slice-td1-j2"
    run_as.read_file(tree / "scratch" / "last-message.md")
    run_as.write_file(tree / "scratch" / "brief.md", "brief")
    run_as.unlink(tree / "scratch" / "devin.atif.json")
    for code, args in (seen[0], seen[2]):
        assert "os.path.realpath" in code and ".startswith(bound)" in code
        assert args[-1] == str(tmp_path)
    code, args = seen[1]
    assert "O_NOFOLLOW" in code and "dir_fd=fd" in code
    assert args[-1] == str(tmp_path)


def test_vendor_exists_and_is_file_are_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    monkeypatch.setattr(run_as, "vendor_root", lambda _: tmp_path)
    calls: list[tuple[str, ...]] = []

    def fake_call(
        account: str,
        code: str,
        *args: str,
        stdin: str | None = None,
    ) -> str:
        calls.append(args)
        return ""

    monkeypatch.setattr(run_as, "python_call", fake_call)
    tree = tmp_path / "vendor" / "slice-td1-j2"
    assert run_as.exists(tree / ".git" / "MERGE_HEAD") is True
    assert run_as.is_file(tree / "src" / "x.py") is True
    assert calls[0][0] == str(tree / ".git" / "MERGE_HEAD")

    def refused(
        account: str,
        code: str,
        *args: str,
        stdin: str | None = None,
    ) -> str:
        raise OSError("vendor operation failed")

    monkeypatch.setattr(run_as, "python_call", refused)
    assert run_as.exists(tree / ".git" / "MERGE_HEAD") is False
    assert run_as.is_file(tree / "src" / "x.py") is False


def test_vendor_directory_reads_refuse_symlink_components(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The vendor owns every component of its tree: a ``worktrees`` dir
    substituted for a link out of the home must not redirect a worker
    listing (review td769880)."""
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    home = tmp_path / "home" / "agent"
    monkeypatch.setattr(run_as, "account_home", lambda account: str(home))
    outside = tmp_path / "worker-only"
    (outside / "slice-td1-j9").mkdir(parents=True)
    inside = home / "precis-slices" / "k" / ".claude"
    inside.mkdir(parents=True)
    (inside / "worktrees").symlink_to(outside)
    assert run_as.iterdir(inside / "worktrees") == []
    inner = home / "precis-slices" / "elsewhere"
    (inner / "slice-td2-j3" / "nested").mkdir(parents=True)
    (inside / "worktrees").unlink()
    (inside / "worktrees").symlink_to(inner)
    assert run_as.iterdir(inside / "worktrees") == []
    assert run_as.iterdir(inside / "worktrees" / "slice-td2-j3") == []
    assert not run_as.is_dir(inside / "worktrees" / "slice-td2-j3")
    assert run_as.is_dir(inner / "slice-td2-j3")
    assert run_as.iterdir(inner) == [inner / "slice-td2-j3"]
    (inside / "worktrees").unlink()
    (inside / "worktrees").symlink_to(home / "elsewhere")
    assert run_as.iterdir(inside / "worktrees") == []
    # A worker-owned dir lists unchanged.
    worker = tmp_path / "checkout" / ".claude" / "worktrees"
    (worker / "slice-td4-j5").mkdir(parents=True)
    assert [e.name for e in run_as.iterdir(worker)] == ["slice-td4-j5"]


def test_acceptance_install_refuses_a_redirected_vendor_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    home = tmp_path / "agent"
    monkeypatch.setattr(run_as, "account_home", lambda _: str(home))
    tree = home / "precis-slices" / "slice-td1-j2"
    tree.parent.mkdir(parents=True)
    worker = tmp_path / "worker"
    worker.mkdir()
    tree.symlink_to(worker, target_is_directory=True)

    def local_call(
        account: str, code: str, *args: str, stdin: str | None = None
    ) -> str:
        done = subprocess.run(
            [sys.executable, "-I", "-c", code, *args],
            input=stdin,
            encoding="utf-8",
            capture_output=True,
            check=False,
            timeout=10,
        )
        if done.returncode:
            raise OSError(done.stderr)
        return done.stdout

    original_resolve = Path.resolve

    def resolve(path: Path, strict: bool = False) -> Path:
        assert not path.is_relative_to(tree.parent)
        return original_resolve(path, strict=strict)

    monkeypatch.setattr(run_as, "python_call", local_call)
    monkeypatch.setattr(Path, "resolve", resolve)
    with pytest.raises(ValueError, match="symlinked or denied"):
        run_slice._install_acceptance_tests(tree, {"tests/test_order.py": ""}, ())
    assert not (worker / "tests").exists()
    tree.unlink()
    tree.mkdir()
    (tree / "tests").symlink_to(worker, target_is_directory=True)
    with pytest.raises(ValueError, match="symlinked or denied"):
        run_slice._install_acceptance_tests(tree, {"tests/test_order.py": ""}, ())
    assert not (worker / "test_order.py").exists()
    (tree / "tests").unlink()
    run_slice._install_acceptance_tests(tree, {"tests/test_order.py": "# supplied"}, ())
    assert (tree / "tests" / "test_order.py").read_text(
        encoding="utf-8"
    ) == "# supplied"


def test_vendor_write_refuses_a_symlinked_parent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    monkeypatch.setattr(run_as, "account_home", lambda _: str(tmp_path))

    def local_call(
        account: str, code: str, *args: str, stdin: str | None = None
    ) -> str:
        done = subprocess.run(
            [sys.executable, "-I", "-c", code, *args],
            input=stdin,
            encoding="utf-8",
            capture_output=True,
            check=False,
            timeout=10,
        )
        if done.returncode:
            raise OSError(done.stderr)
        return done.stdout

    monkeypatch.setattr(run_as, "python_call", local_call)
    root = tmp_path / "precis-slices"
    dest = root / "attempt" / "tests" / "test_order.py"
    run_as.write_file(dest, "# supplied\n")
    assert dest.read_text(encoding="utf-8") == "# supplied\n"
    alias = root / "alias"
    alias.symlink_to(dest.parent.parent, target_is_directory=True)
    with pytest.raises(OSError):
        run_as.write_file(alias / "tests" / dest.name, "# redirected\n")
    assert dest.read_text(encoding="utf-8") == "# supplied\n"


def test_patch_id_keeps_its_original_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(run_as.RUN_AS_ENV, raising=False)

    def git(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv[-2:] == ["patch-id", "--stable"]
        assert kwargs["timeout"] == 120
        assert kwargs["input"] == "diff"
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(run_slice.subprocess, "run", git)
    assert run_slice._patch_id("diff", tmp_path).returncode == 0


def test_compile_gate_ignores_a_py_named_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``compileall`` recurses into a directory argument: a changed path
    named ``*.py`` that is a directory must not reach the probe — the
    regular-file gate is the pre-run-as behavior (review td769880)."""
    monkeypatch.delenv(run_as.RUN_AS_ENV, raising=False)
    (tmp_path / "pkg.py").mkdir()
    (tmp_path / "pkg.py" / "planted.py").write_text("def broken(:\n", encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(argv: list[str], cwd: Path, timeout: float) -> Any:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(run_slice, "_run", fake_run)
    assert run_slice._compile_gate(tmp_path, ["pkg.py"]) is None
    assert calls == []
    (tmp_path / "real.py").write_text("x = 1\n", encoding="utf-8")
    assert run_slice._compile_gate(tmp_path, ["pkg.py", "real.py"]) is True
    [argv] = calls
    assert argv[-1] == "real.py" and "pkg.py" not in argv


def test_submit_refuses_missing_sudo_rule_without_spending_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    monkeypatch.setattr(run_slice, "factory_off", lambda: False)
    monkeypatch.setattr(
        run_as,
        "probe_run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 1, "", "sudo refused"),
    )
    meta: dict[str, Any] = {"params": {"todo_id": 1}}
    failures: list[str] = []
    ctx = SimpleNamespace(
        meta=meta,
        store=None,
        set_meta=lambda **updates: meta.update(updates),
        record_failure=failures.append,
    )
    assert run_slice.submit(ctx, None) is None
    assert meta[run_slice.ATTEMPT_FREE_KEY] == "vendor-hop"
    assert failures == [
        "run_slice: vendor hop unavailable; next: dark-factory-arming step 10"
    ]


def _vendor_python_local(
    account: str, code: str, *args: str, stdin: str | None = None
) -> str:
    """Run the vendor-interpreter code locally — the tests share one uid."""
    done = subprocess.run(
        [sys.executable, "-I", "-c", code, *args],
        input=stdin,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=10,
    )
    if done.returncode:
        raise OSError(done.stderr)
    return done.stdout


def test_vendor_read_refuses_a_symlinked_parent_inside_the_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A symlinked parent INSIDE the account's root passed the realpath
    bound and redirected the worker's read to a sibling attempt's file —
    or wherever a swap landed it between check and open (review td769880).
    The parent now opens component-by-component with O_NOFOLLOW."""
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    root = tmp_path / "vendor"
    monkeypatch.setattr(run_as, "vendor_root", lambda _: root)
    sibling = root / "slice-td1-j3" / "scratch"
    sibling.mkdir(parents=True)
    target = sibling / "last-message.md"
    target.write_text("other attempt\n", encoding="utf-8")
    tree = root / "slice-td1-j2"
    tree.mkdir(parents=True)
    (tree / "scratch").symlink_to(sibling, target_is_directory=True)
    monkeypatch.setattr(run_as, "python_call", _vendor_python_local)
    with pytest.raises(OSError):
        run_as.read_file(tree / "scratch" / "last-message.md")
    # A real file under the same root still reads.
    assert run_as.read_file(target) == "other attempt\n"


def test_vendor_is_file_refuses_a_link_into_a_sibling_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``is_file`` bounded to the account root once accepted a leaf link
    pointing at another attempt's file — the ``_slice_test_exists`` hole
    (review td769880). The leaf is lstat'd now, not isfile'd after
    resolution."""
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    root = tmp_path / "vendor"
    monkeypatch.setattr(run_as, "vendor_root", lambda _: root)
    real = root / "slice-td1-j3" / "tests" / "test_a.py"
    real.parent.mkdir(parents=True)
    real.write_text("x = 1\n", encoding="utf-8")
    tree = root / "slice-td1-j2"
    (tree / "tests").mkdir(parents=True)
    link = tree / "tests" / "test_a.py"
    link.symlink_to(real)
    linked_parent = root / "slice-td1-j4" / "tests"
    linked_parent.parent.mkdir(parents=True)
    linked_parent.symlink_to(real.parent, target_is_directory=True)
    monkeypatch.setattr(run_as, "python_call", _vendor_python_local)
    assert run_as.is_file(real) is True
    assert run_as.is_file(link) is False
    assert run_as.is_file(linked_parent / "test_a.py") is False
    assert run_as.exists(link) is True  # the name is there; the link counts
    assert run_as.exists(tree / "tests" / "missing.py") is False


def test_vendor_lstat_never_follows_a_substituted_component(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``_sweep_one`` reads a leftover's age and kind without following
    links: a component the vendor swaps in after the listing answers
    ``None``, not metadata of the link's target (review td769880)."""
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    root = tmp_path / "vendor"
    monkeypatch.setattr(run_as, "vendor_root", lambda _: root)
    wt = root / "k" / ".claude" / "worktrees"
    wt.mkdir(parents=True)
    entry = wt / "slice-td9-j9.cut-1234abcd"
    entry.mkdir()
    assert run_as.lstat(entry) is not None
    assert run_as.lexists(entry)
    sibling = root / "elsewhere"
    (sibling / entry.name).mkdir(parents=True)
    entry.rmdir()
    wt.rmdir()
    wt.symlink_to(sibling, target_is_directory=True)
    assert run_as.lstat(entry) is None
    assert not run_as.lexists(entry)
    # A worker-owned path reads normally.
    worker = tmp_path / "worker"
    worker.mkdir()
    assert run_as.lstat(worker) is not None


def test_the_vendor_sweep_skips_an_entry_behind_a_swapped_parent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``_sweep_one`` never reads a leftover through a parent the vendor
    substituted after the listing (review td769880)."""
    from precis.workers.job_types import _slice_ws

    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    root = tmp_path / "vendor"
    monkeypatch.setattr(run_as, "vendor_root", lambda _: root)
    wt = root / "k" / ".claude" / "worktrees"
    sibling = root / "elsewhere"
    (sibling / "slice-td9-j9.cut-1234abcd").mkdir(parents=True)
    wt.mkdir(parents=True)
    wt.rmdir()
    wt.symlink_to(sibling, target_is_directory=True)
    entry = wt / "slice-td9-j9.cut-1234abcd"
    calls: list[Any] = []

    def settle(*a: Any) -> Any:
        calls.append(a)
        return None

    notes = _slice_ws._sweep_one(entry, settle, None)
    assert notes == []
    assert calls == []


def test_patch_id_hops_only_for_a_vendor_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With ``PRECIS_RUN_AS`` unset ``_patch_id`` is the plain,
    full-environment subprocess it was — ``_git``'s scrubbed env must not
    reach it (review td769880); a vendor ``cwd`` goes through the hop."""
    monkeypatch.delenv(run_as.RUN_AS_ENV, raising=False)
    git_calls: list[Any] = []

    def fake_git(*a: Any, **k: Any) -> subprocess.CompletedProcess[str]:
        git_calls.append((a, k))
        return subprocess.CompletedProcess(a[0], 0, "", "")

    monkeypatch.setattr(run_slice, "_git", fake_git)
    runs: list[Any] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        runs.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(run_slice.subprocess, "run", fake_run)
    assert run_slice._patch_id("diff", tmp_path).returncode == 0
    assert git_calls == []
    [(argv, kwargs)] = runs
    assert argv == ["git", "patch-id", "--stable"]
    assert kwargs["input"] == "diff"
    assert kwargs.get("env") is None  # inherits, GIT config overrides included
    monkeypatch.setenv(run_as.RUN_AS_ENV, "agent")
    monkeypatch.setattr(run_as, "vendor_root", lambda _: tmp_path / "vendor")
    tree = tmp_path / "vendor" / "k" / ".claude" / "worktrees" / "slice-td1-j2"
    assert run_slice._patch_id("diff", tree).returncode == 0
    assert git_calls[0][0][0] == ["patch-id", "--stable"]
    assert git_calls[0][1]["stdin"] == "diff"
