"""Cross the factory's OS-account boundary with an explicit sudo target.

Vendor commands receive only the slice allowlist and scoped credentials.
Git and filesystem operations on vendor paths run with vendor permissions.
The operator installs the command rule in dark-factory-arming step 10.
"""

from __future__ import annotations

import inspect
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

RUN_AS_ENV = "PRECIS_RUN_AS"

_ACCOUNT = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")

# Launch inputs are built by slice_env, and plumbing has two explicit
# Git variables. Limit the hop independently of either caller's env.
_ALLOWED = frozenset(
    {
        "TERM",
        "LANG",
        "LC_ALL",
        "TZ",
        "UV_PYTHON",
        "PRECIS_FACTORY",
        "PRECIS_RUN_SLICE_MODEL",
        "PRECIS_RUN_SLICE_MAX_TURNS",
        "PRECIS_RUN_SLICE_WALL_S",
        "PRECIS_SLICE_ID",
        "PRECIS_SLICE_EFFORT",
        "PRECIS_SLICE_JOB",
        "PRECIS_NO_AUTOREAP",
        "PRECIS_MCP_TOKEN",
        "PRECIS_MCP_HTTP_PORT",
        "GIT_CEILING_DIRECTORIES",
        "GIT_INDEX_FILE",
        "KIMI_MODEL_API_KEY",
        "KIMI_MODEL_BASE_URL",
        "KIMI_MODEL_PROVIDER_TYPE",
        "KIMI_CODE_TRUST_WORKSPACE",
        "KIMI_MODEL_NAME",
    }
)


_PRESENCE_TTL_S = 60.0
_presence: dict[str, tuple[float, bool]] = {}


def run_as_account() -> str | None:
    """The configured vendor account, ``None`` when unset. A malformed
    name fails closed."""
    raw = os.environ.get(RUN_AS_ENV, "").strip()
    if not raw:
        return None
    if sys.platform == "win32":
        raise ValueError(f"{RUN_AS_ENV} requires a POSIX host")
    import pwd

    if not _ACCOUNT.fullmatch(raw) or raw == "root":
        raise ValueError(f"{RUN_AS_ENV} must name a non-root vendor account")
    try:
        uid = pwd.getpwnam(raw).pw_uid
    except KeyError:
        return raw  # The non-interactive probe reports a missing account.
    if uid in {0, os.geteuid()}:
        raise ValueError(f"{RUN_AS_ENV} must identify a separate non-root account")
    return raw


def account_home(account: str) -> str:
    """The vendor account's home: its passwd entry, else the OS default."""
    import pwd

    try:
        return pwd.getpwnam(account).pw_dir
    except KeyError:
        return ("/Users/" if sys.platform == "darwin" else "/home/") + account


SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin"
SYSTEM_COMMANDS = frozenset({"git", "kill", "test", "python3", "true", "bwrap"})
VENDOR_COMMANDS = frozenset({"claude", "codex", "devin", "kimi", "uv"})


def vendor_root(account: str) -> Path:
    return Path(account_home(account)) / "precis-slices"


def path_account(path: Path) -> str | None:
    account = run_as_account()
    if account is None:
        return None
    roots = (vendor_root(account), Path(account_home(account)))
    # Check the lexical path too, so a vendor symlink cannot opt out.
    lexical = Path(os.path.abspath(path))
    if any(lexical.is_relative_to(root) for root in roots):
        return account
    resolved = path.resolve()
    if any(resolved.is_relative_to(root.resolve()) for root in roots):
        return account
    return None


def _binary(name: str, account: str) -> str:
    command = Path(name).name
    if command in VENDOR_COMMANDS:
        return str(Path(account_home(account)) / ".local/bin" / command)
    if command in SYSTEM_COMMANDS:
        return shutil.which(command, path=SYSTEM_PATH) or f"/usr/bin/{command}"
    raise ValueError(f"unsupported vendor command {name!r}")


def wrap(
    argv: list[str],
    account: str | None,
    env: dict[str, str] | None = None,
    *,
    cwd: Path | None = None,
) -> tuple[list[str], dict[str, str] | None]:
    """``argv`` and its env for a start as ``account``: unchanged when
    ``account`` is ``None``. ``env`` ``None`` means the probe default (only
    ``PATH`` and ``LANG`` of this process)."""
    if account is None:
        return argv, env
    if not _ACCOUNT.fullmatch(account) or account == "root":
        raise ValueError("the hop requires a non-root vendor account")
    src = (
        env
        if env is not None
        else {k: os.environ[k] for k in ("PATH", "LANG") if k in os.environ}
    )
    home = account_home(account)
    carried = {k: v for k, v in src.items() if k in _ALLOWED and v}
    carried["PATH"] = f"{home}/.local/bin:{SYSTEM_PATH}"
    cmd = ["/usr/bin/sudo", "-n", "-H", "-u", account]
    if cwd is not None:
        cmd += ["-D", str(cwd)]
    cmd.append("--preserve-env=" + ",".join(sorted(carried)))
    cmd += ["--", _binary(argv[0], account), *argv[1:]]
    return cmd, carried


def probe_run(
    argv: list[str],
    *,
    timeout: float = 15.0,
    account: str | None = None,
    vendor: bool = True,
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` for a one-off lane-CLI probe, as the vendor
    account when one is configured (the login lives in its home, which the
    worker account cannot read)."""
    target = (account or run_as_account()) if vendor else None
    cmd, env = wrap(argv, target, cwd=Path(account_home(target)) if target else None)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
        env=env,
    )


def binary_present(binary: str) -> bool | None:
    """Whether the vendor account can exec ``binary`` (a name on its PATH
    or an absolute path); ``None`` when no account is configured, so the
    caller keeps its own check. Cached briefly: heartbeat and submit both
    ask."""
    account = run_as_account()
    if account is None:
        return None
    key = f"{account}:{binary}"
    now = time.monotonic()
    hit = _presence.get(key)
    if hit is not None and hit[0] > now:
        return hit[1]
    try:
        ok = (
            probe_run(["test", "-x", _binary(binary, account)], timeout=10.0).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        ok = False
    _presence[key] = (now + _PRESENCE_TTL_S, ok)
    return ok


def _hop_kill(
    account: str, args: list[str], *, timeout: float = 10.0
) -> subprocess.CompletedProcess[str]:
    """``kill <args>`` as ``account`` through the same sudo hop."""
    return probe_run(["kill", *args], timeout=timeout, account=account)


def signal_group(pgid: int, sig: int, account: str | None) -> None:
    """Send ``sig`` to the session group ``pgid``. Without an account this
    is ``os.killpg`` exactly. With one the vendor's members are ALWAYS
    signalled through the hop (``sudo -n -u <account> kill -<sig> -- -<pgid>``):
    a group launched through :func:`wrap` holds the worker-owned wrapper
    shell beside the root sudo and the vendor-uid CLI, and ``kill(2)``
    reports success once ANY member took the signal — a direct ``killpg``
    "success" only ever proves the wrapper shell got it, so the hop's
    answer, not the direct call's, closes the call. Its only closures are
    a delivery (rc 0), an ESRCH (the vendor sees an empty group — the
    direct signal covered what was there) and the vendor's own EPERM (no
    vendor-owned member — a worker-only group the direct signal covered).
    A refused or lost hop proves nothing about the vendor's members, so it
    raises — what ``os.killpg`` itself raises: ``ProcessLookupError`` when
    nothing delivered and the vendor sees an empty group, else
    ``PermissionError``."""
    if account is None:
        os.killpg(pgid, sig)
        return
    refused = False
    try:
        os.killpg(pgid, sig)
    except PermissionError:
        refused = True
    try:
        done = _hop_kill(account, [f"-{int(sig)}", "--", f"-{pgid}"])
    except (OSError, subprocess.SubprocessError) as exc:
        raise PermissionError(f"kill -{int(sig)} -{pgid} as {account}: {exc}") from exc
    if done.returncode == 0:
        return
    err = done.stderr or ""
    if "No such process" in err:
        if refused:
            raise ProcessLookupError(pgid)
        return  # the direct signal landed; the vendor has no member left
    if "Operation not permitted" in err and not refused:
        return  # no vendor-owned member: the direct signal covered the group
    raise PermissionError(f"kill -{int(sig)} -{pgid} as {account} failed")


def group_alive(pgid: int, account: str | None) -> bool:
    """Signal-0 on ``pgid`` with the hop of :func:`signal_group`: EPERM from
    the worker's own ``killpg`` is the vendor's group answering, not a
    foreign one, so it is asked again as the vendor account. Without an
    account EPERM stays "not ours" (``False``). With one, only the vendor's
    own ESRCH reads as gone: a refused hop and the vendor's EPERM on
    foreign members both leave live members unproven, so the group counts
    as alive — a settle must never race a vendor process it cannot see."""
    try:
        os.killpg(pgid, 0)
        return True
    except PermissionError:
        if account is None:
            return False
    except OSError:
        return False
    try:
        done = _hop_kill(account, ["-0", "--", f"-{pgid}"])
    except (OSError, subprocess.SubprocessError):
        return True  # cannot tell: assume it still runs, never race a sweep
    return done.returncode == 0 or "No such process" not in (done.stderr or "")


def python_call(account: str, code: str, *args: str, stdin: str | None = None) -> str:
    argv, env = wrap(
        ["python3", "-I", "-c", code, *args], account, cwd=Path(account_home(account))
    )
    done = subprocess.run(
        argv,
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    if done.returncode:
        raise OSError(f"vendor operation failed: {done.stderr.strip()[:250]}")
    return done.stdout


def read_file(path: Path, *, errors: str = "strict") -> str:
    """Read a regular file with vendor permissions for paths in its tree.
    The parent opens through :func:`_open_directory` — every component
    ``O_NOFOLLOW`` — and the leaf refuses a link outright, so no
    substitution between check and open, and no link pointing elsewhere
    in the account's tree (a sibling attempt's file), ever stands in for
    the file the worker named."""
    account = path_account(path)
    if account is None:
        return path.read_text(encoding="utf-8", errors=errors)
    return python_call(
        account,
        "import os, stat, sys\nfrom pathlib import Path\n"
        + inspect.getsource(_open_directory)
        + """
p = Path(sys.argv[1])
bound = os.path.realpath(sys.argv[3]) + os.sep
assert os.path.realpath(p).startswith(bound)
parent = _open_directory(p.parent)
try:
    fd = os.open(
        p.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
    )
finally:
    os.close(parent)
assert stat.S_ISREG(os.fstat(fd).st_mode)
sys.stdout.write(os.fdopen(fd, encoding='utf-8', errors=sys.argv[2]).read())
""",
        str(path),
        errors,
        str(vendor_root(account)),
    )


# Used locally for sweep reads and in the vendor interpreter for writes.
# Each open is relative to the already-open parent, so a renamed component
# cannot make the next operation follow a symlink.
def _open_directory(path: Path, *, create: bool = False) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def validate_vendor_files(account: str, root: Path, paths: list[str]) -> None:
    """Check supplied file destinations before writing any of them."""
    python_call(
        account,
        "import os, stat, sys\nfrom pathlib import Path\n"
        + inspect.getsource(_open_directory)
        + """
root = Path(sys.argv[1])
assert root.is_relative_to(sys.argv[2])
os.close(_open_directory(root))
for name in sys.argv[3:]:
    dest = root / name
    try:
        parent = _open_directory(dest.parent)
    except FileNotFoundError:
        continue
    try:
        mode = os.stat(dest.name, dir_fd=parent, follow_symlinks=False).st_mode
        if not stat.S_ISREG(mode):
            raise ValueError(name)
    except FileNotFoundError:
        pass
    finally:
        os.close(parent)
""",
        str(root),
        str(vendor_root(account)),
        *paths,
    )


def write_file(path: Path, text: str, *, account: str | None = None) -> None:
    account = account or path_account(path)
    if account is None:
        path.write_text(text, encoding="utf-8")
        return
    python_call(
        account,
        "import os, sys\nfrom pathlib import Path\n"
        + inspect.getsource(_open_directory)
        + """
os.umask(0o077)
p = Path(sys.argv[1])
assert p.parent.is_relative_to(sys.argv[2])
parent = _open_directory(p.parent, create=True)
try:
    try:
        os.unlink(p.name, dir_fd=parent)
    except FileNotFoundError:
        pass
    fd = os.open(p.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
finally:
    os.close(parent)
with os.fdopen(fd, 'w', encoding='utf-8') as stream:
    stream.write(sys.stdin.read())
""",
        os.path.abspath(path),
        str(vendor_root(account)),
        stdin=text,
    )


def _vendor_test(account: str, path: Path, check: str) -> bool:
    """``os.path`` answer for a vendor path, without following links:
    the parent opens through :func:`_open_directory` and the leaf is
    lstat'd, so a substituted directory — or a leaf link pointing into a
    sibling attempt — never answers for a path the worker did not name.
    ``False`` on any refusal or hop failure."""
    try:
        python_call(
            account,
            "import os, stat, sys\nfrom pathlib import Path\n"
            + inspect.getsource(_open_directory)
            + """
p = Path(sys.argv[1])
assert os.path.abspath(p).startswith(os.path.abspath(sys.argv[2]) + os.sep)
try:
    parent = _open_directory(p.parent)
except FileNotFoundError:
    sys.exit(1)
try:
    mode = os.stat(p.name, dir_fd=parent, follow_symlinks=False).st_mode
except FileNotFoundError:
    sys.exit(1)
finally:
    os.close(parent)
checks = {
    "exists": True,
    "isfile": stat.S_ISREG(mode),
    "isdir": stat.S_ISDIR(mode),
}
sys.exit(0 if checks[sys.argv[3]] else 1)
""",
            str(path),
            str(vendor_root(account)),
            check,
        )
    except OSError:
        return False
    return True


def exists(path: Path) -> bool:
    account = path_account(path)
    if account is None:
        return path.exists()
    return _vendor_test(account, path, "exists")


def is_file(path: Path) -> bool:
    """A regular file after resolving links — the ``compiled`` gate's
    probe (a directory named ``*.py`` must not pass it)."""
    account = path_account(path)
    if account is None:
        return path.is_file()
    return _vendor_test(account, path, "isfile")


def unlink(path: Path) -> None:
    account = path_account(path)
    if account is None:
        path.unlink(missing_ok=True)
    else:
        python_call(
            account,
            "import os, sys\nfrom pathlib import Path\n"
            + inspect.getsource(_open_directory)
            + """
p = Path(sys.argv[1])
bound = os.path.realpath(sys.argv[2]) + os.sep
assert os.path.realpath(p.parent).startswith(bound)
try:
    parent = _open_directory(p.parent)
except FileNotFoundError:
    sys.exit(0)
try:
    try:
        os.unlink(p.name, dir_fd=parent)
    except FileNotFoundError:
        pass
finally:
    os.close(parent)
""",
            str(path),
            str(vendor_root(account)),
        )


def lstat(path: Path) -> os.stat_result | None:
    """The entry's own metadata — no link followed, leaf or component.
    On a vendor path the parent opens through :func:`_open_directory`
    like :func:`iterdir`, so a component the vendor substituted after the
    listing answers about nothing. ``None`` on any refusal."""
    if path_account(path) is None:
        try:
            return path.lstat()
        except OSError:
            return None
    try:
        parent = _open_directory(Path(os.path.abspath(path)).parent)
        try:
            return os.stat(Path(path).name, dir_fd=parent, follow_symlinks=False)
        finally:
            os.close(parent)
    except OSError:
        return None


def lexists(path: Path) -> bool:
    """``os.path.lexists``: the name is there, a dangling link included."""
    return lstat(path) is not None


def iterdir(folder: Path) -> list[Path]:
    """List a sweep directory, refusing every symlink on a vendor path."""
    account = path_account(folder)
    try:
        if account is not None:
            root = vendor_root(account)
            path = Path(os.path.abspath(folder))
            if not (
                root.is_relative_to(account_home(account)) and path.is_relative_to(root)
            ):
                return []
            fd = _open_directory(path)
            try:
                return [folder / name for name in os.listdir(fd)]
            finally:
                os.close(fd)
        return list(folder.iterdir())
    except OSError:
        return []


def is_dir(path: Path) -> bool:
    """Check attempt directory entries without following a vendor symlink."""
    if path_account(path) is None:
        return path.is_dir()
    try:
        fd = _open_directory(Path(os.path.abspath(path)))
        os.close(fd)
        return True
    except OSError:
        return False
