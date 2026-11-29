"""scripts/aider-local — the chat-wire harness for the local model (gr573338).

The harness drives aider against the serving node's SGLang and verifies
the commit aider makes (HEAD moved, only named files changed, clean
tree). These tests never contact a serving node: the health endpoint is
a local ``http.server``, the overlay is the same fixture shape
``tests/test_claude_local.py`` uses, and ``uvx`` is a stub that records
its argv and simulates aider's commit — or its failure to commit.
"""

from __future__ import annotations

import http.server
import os
import stat
import subprocess
import sys
import threading
from collections.abc import Generator
from pathlib import Path

import pytest

from tests._script import load_script

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX-only launcher + stub shells"
)

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "aider-local"

aider_local = load_script("aider_local_mod", SCRIPT)

# Fixture overlay (RFC 5737 addresses, made-up names): the serving node is
# the first host of the ``sglang_serving`` group.
_OVERLAY = """\
all:
  children:
    linux:
      hosts:
        maple:
          ansible_host: 127.0.0.1
    sglang_serving:
      hosts:
        maple:
"""


class _Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def health_server() -> Generator[str, None, None]:
    """A ``/health`` endpoint on an ephemeral port — the SGLang stand-in."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Health)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    thread.join(timeout=5)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A clean git repo with one committed file — the task tree."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "target.py").write_text('"""Doc."""\n\nX = 1\n', encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _stub_uvx(bin_dir: Path) -> None:
    """A stub ``uvx`` that stands in for aider: it records its argv on
    stdout, then simulates the model's edit and aider's auto-commit (or
    the failure mode named by the ``STUB_MODE`` env it receives)."""
    body = (
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$@"\n'
        'case "$STUB_MODE" in\n'
        "  noop) exit 0 ;;\n"
        "  stray) printf 'stray\\n' >> stray.py ; git add stray.py ;;\n"
        '  *) printf "# edited\\n" >> "$STUB_EDIT" ; git add "$STUB_EDIT" ;;\n'
        "esac\n"
        'if [ "$STUB_MODE" != "noop" ]; then\n'
        "  git commit -q -m aider-stub\n"
        "fi\n"
    )
    path = bin_dir / "uvx"
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _run(
    cwd: Path,
    args: list[str],
    *,
    env_extra: dict[str, str] | None = None,
    stub_mode: str = "edit-named",
    extra_bin: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    bin_dir = extra_bin or cwd.parent / "bin"
    bin_dir.mkdir(exist_ok=True)
    _stub_uvx(bin_dir)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_MODE": stub_mode,
        "STUB_EDIT": str(cwd / "target.py"),
    }
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


class TestArgv:
    def test_the_smoke_tested_flag_set(self, tree: Path) -> None:
        """The flags reproduce the 2026-11-06 smoke run (gr573338): chat
        completions, diff edit format, no repo map, no release notes,
        history files under scratch, edit auto-accept, one message."""
        argv = aider_local.build_argv(
            base="http://maple:8000/v1",
            model="openai/gpt-oss-120b",
            package="aider-chat==0.86.2",
            tree=tree,
            task="do the task",
            files=["src/x.py"],
        )
        assert argv[:2] == ["uvx", "--python"]
        assert "3.12" in argv
        assert "aider-chat==0.86.2" in argv
        for flag, value in (
            ("--openai-api-base", "http://maple:8000/v1"),
            ("--openai-api-key", "local"),
            ("--model", "openai/gpt-oss-120b"),
            ("--edit-format", "diff"),
            ("--map-tokens", "0"),
        ):
            assert argv[argv.index(flag) + 1] == value
        for flag in ("--no-show-release-notes", "--no-gitignore", "--yes-always"):
            assert flag in argv
        for flag in ("--chat-history-file", "--input-history-file"):
            assert str(tree / "scratch") in argv[argv.index(flag) + 1]
        assert argv[argv.index("--message") + 1] == "do the task"
        assert argv[-1] == "src/x.py"

    def test_health_probe_uses_sglang_health_path(self, health_server: str) -> None:
        assert aider_local.server_healthy(f"{health_server}/v1") is True

    def test_health_probe_times_out_on_a_dead_port(self) -> None:
        assert aider_local.server_healthy("http://127.0.0.1:1/v1", timeout=1) is False


class TestVerifyCommit:
    def test_a_verified_commit_reports_no_problems(self, tree: Path) -> None:
        before = _git(tree, "rev-parse", "HEAD")
        (tree / "target.py").write_text('"""Doc."""\n\nX = 2\n', encoding="utf-8")
        _git(tree, "commit", "-qam", "edit")
        assert aider_local.verify_commit(tree, before, ["target.py"]) == []

    def test_no_commit_is_a_problem(self, tree: Path) -> None:
        before = _git(tree, "rev-parse", "HEAD")
        problems = aider_local.verify_commit(tree, before, ["target.py"])
        assert problems == ["aider exited cleanly but made no commit"]

    def test_empty_commit_is_a_problem(self, tree: Path) -> None:
        before = _git(tree, "rev-parse", "HEAD")
        _git(tree, "commit", "--allow-empty", "-qm", "empty")
        problems = aider_local.verify_commit(tree, before, ["target.py"])
        assert problems == ["commit range has no changes to named files"]

    def test_a_stray_file_is_a_problem(self, tree: Path) -> None:
        before = _git(tree, "rev-parse", "HEAD")
        (tree / "other.py").write_text("Y = 1\n", encoding="utf-8")
        _git(tree, "add", ".")
        _git(tree, "commit", "-q", "-m", "stray")
        problems = aider_local.verify_commit(tree, before, ["target.py"])
        assert any("unnamed files" in p and "other.py" in p for p in problems)

    def test_a_dirty_tree_is_a_problem(self, tree: Path) -> None:
        before = _git(tree, "rev-parse", "HEAD")
        (tree / "target.py").write_text('"""Doc."""\n\nX = 2\n', encoding="utf-8")
        _git(tree, "commit", "-qam", "edit")
        (tree / "leftover.py").write_text("Z = 1\n", encoding="utf-8")
        problems = aider_local.verify_commit(tree, before, ["target.py"])
        assert any("not clean" in p and "leftover.py" in p for p in problems)


class TestEndToEnd:
    def test_base_override_skips_the_overlay_lookup(
        self, tree: Path, health_server: str
    ) -> None:
        proc = _run(
            tree,
            ["delete the X line", "target.py"],
            env_extra={"AIDER_LOCAL_BASE": f"{health_server}/v1"},
        )
        assert proc.returncode == 0, proc.stderr
        assert "verified commit" in proc.stdout
        # the stub uvx printed the argv it received: the task rides
        # --message, the named file is the last argument
        lines = proc.stdout.splitlines()
        assert lines[lines.index("--message") + 1] == "delete the X line"
        assert lines[lines.index("--message") + 2] == "target.py"

    def test_overlay_lookup_resolves_the_serving_group(
        self, tree: Path, health_server: str, tmp_path: Path
    ) -> None:
        """Without AIDER_LOCAL_BASE the node comes from the fixture
        overlay's sglang_serving group via lib/node-host.sh — the same
        resolution scripts/claude-local makes."""
        overlay = tmp_path / "hosts.yml"
        overlay.write_text(_OVERLAY, encoding="utf-8")
        port = health_server.rsplit(":", 1)[1]
        proc = _run(
            tree,
            ["delete the X line", "target.py"],
            env_extra={
                "CLUSTER_INVENTORY": str(overlay),
                "AIDER_LOCAL_PORT": port,
            },
        )
        assert proc.returncode == 0, proc.stderr
        assert "verified commit" in proc.stdout

    def test_aider_without_a_commit_fails_verification(
        self, tree: Path, health_server: str
    ) -> None:
        proc = _run(
            tree,
            ["delete the X line", "target.py"],
            env_extra={"AIDER_LOCAL_BASE": f"{health_server}/v1"},
            stub_mode="noop",
        )
        assert proc.returncode == 1
        assert "made no commit" in proc.stderr

    def test_a_commit_touching_an_unnamed_file_fails_verification(
        self, tree: Path, health_server: str
    ) -> None:
        proc = _run(
            tree,
            ["delete the X line", "target.py"],
            env_extra={"AIDER_LOCAL_BASE": f"{health_server}/v1"},
            stub_mode="stray",
        )
        assert proc.returncode == 1
        assert "unnamed files" in proc.stderr

    def test_an_unhealthy_server_is_exit_2(self, tree: Path) -> None:
        proc = _run(
            tree,
            ["delete the X line", "target.py"],
            env_extra={"AIDER_LOCAL_BASE": "http://127.0.0.1:1/v1"},
        )
        assert proc.returncode == 2
        assert "not healthy" in proc.stderr

    def test_a_dirty_tree_is_exit_2(self, tree: Path, health_server: str) -> None:
        (tree / "dirty.py").write_text("D = 1\n", encoding="utf-8")
        proc = _run(
            tree,
            ["delete the X line", "target.py"],
            env_extra={"AIDER_LOCAL_BASE": f"{health_server}/v1"},
        )
        assert proc.returncode == 2
        assert "not clean" in proc.stderr

    def test_a_missing_file_is_exit_2(self, tree: Path, health_server: str) -> None:
        proc = _run(
            tree,
            ["delete the X line", "absent.py"],
            env_extra={"AIDER_LOCAL_BASE": f"{health_server}/v1"},
        )
        assert proc.returncode == 2
        assert "not a file" in proc.stderr
