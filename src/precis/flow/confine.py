"""Bubblewrap confinement for commands run as the sessions' account."""

from __future__ import annotations

import contextlib
import os
import secrets
from collections.abc import Callable, Sequence
from pathlib import Path

from precis.flow import host
from precis.utils import run_as


def bwrap_args(home: Path, tree: Path, *, writable: bool) -> list[str]:
    """The bubblewrap arguments, without the program name or trailing ``--``."""
    bind_tree = "--bind" if writable else "--ro-bind"
    return [
        "--unshare-all",
        "--share-net",
        "--die-with-parent",
        "--new-session",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/sbin",
        "/sbin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--ro-bind",
        "/etc",
        "/etc",
        "--ro-bind-try",
        "/run/systemd/resolve",
        "/run/systemd/resolve",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--tmpfs",
        str(home),
        "--ro-bind-try",
        str(home / ".local"),
        str(home / ".local"),
        "--bind-try",
        str(home / ".local/share/uv"),
        str(home / ".local/share/uv"),
        "--bind-try",
        str(home / ".cache/uv"),
        str(home / ".cache/uv"),
        "--bind-try",
        str(home / ".claude"),
        str(home / ".claude"),
        "--bind-try",
        str(home / ".claude.json"),
        str(home / ".claude.json"),
        "--bind-try",
        str(home / ".codex"),
        str(home / ".codex"),
        bind_tree,
        str(tree),
        str(tree),
        "--chdir",
        str(tree),
        "--setenv",
        "HOME",
        str(home),
        "--setenv",
        "PATH",
        f"{home}/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "--setenv",
        "LANG",
        "C.UTF-8",
    ]


class BwrapHost:
    """Sessions and checks as a second account, confined by bubblewrap.

    Every start asks the hop for no working directory: the sudo rule of a
    sessions' account grants none. Git is told its directory, bubblewrap
    changes into the tree itself, and the rest take absolute paths.
    """

    def __init__(self, account: str) -> None:
        self.account = account
        self.home = Path(run_as.account_home(account))
        self._root = run_as.vendor_root(account) / "flow"

    def _python(self, code: str, path: Path) -> None:
        cmd, env = run_as.wrap(["python3", "-I", "-c", code, str(path)], self.account)
        ran = host.run_process(cmd, cwd=Path("/"), env=env, timeout_s=120)
        if ran.rc != 0:
            raise OSError(f"as {self.account}: {ran.err.strip()[-250:]}")

    def workdir(self, name: str) -> Path:
        """A fresh directory below the host root, owned by the account."""
        path = self._root / f"{name}-{secrets.token_hex(4)}"
        self._python(
            "import os, sys\nos.makedirs(sys.argv[1], mode=0o700, exist_ok=False)",
            path,
        )
        return path

    def remove(self, path: Path) -> None:
        """Delete a work directory below the root, nothing outside it."""
        root = Path(os.path.abspath(self._root))
        target = Path(os.path.abspath(path))
        if target == root or not target.is_relative_to(root):
            raise ValueError(f"not a flow work directory: {path}")
        self._python(
            "import shutil, sys\nshutil.rmtree(sys.argv[1], ignore_errors=True)",
            target,
        )

    def _kill(self, pgid: int, sig: int) -> None:
        """Signal the group: sudo takes it from this account and passes it
        on; the account's own members take it through the hop. A killed
        sudo ends its bubblewrap, which dies with its parent."""
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, sig)
        cmd, env = run_as.wrap(["kill", f"-{int(sig)}", "--", f"-{pgid}"], self.account)
        host.run_process(cmd, cwd=Path("/"), env=env, timeout_s=10)

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout_s: float,
        stdin: str | None = None,
    ) -> host.Ran:
        """A trusted command as the sessions' account, not confined."""
        argv = list(argv)
        if argv[0] == "git":
            argv[1:1] = ["-C", str(cwd)]
        cmd, env = run_as.wrap(argv, self.account)
        return host.run_process(
            cmd,
            cwd=Path("/"),
            env=env,
            timeout_s=timeout_s,
            stdin=stdin,
            kill=self._kill,
        )

    def confined(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        writable: bool,
        timeout_s: float,
        stdin: str | None = None,
        tick: Callable[[], bool] | None = None,
    ) -> host.Ran:
        """An untrusted command inside bubblewrap as the sessions' account."""
        cmd, env = run_as.wrap(
            ["bwrap", *bwrap_args(self.home, cwd, writable=writable), "--", *argv],
            self.account,
        )
        return host.run_process(
            cmd,
            cwd=Path("/"),
            env=env,
            timeout_s=timeout_s,
            stdin=stdin,
            tick=tick,
            kill=self._kill,
        )
