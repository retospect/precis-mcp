"""The lander's OWNED-OBJECT primitive (gr8888659, lane 7a-3p).

Every first-round review of 7a-3b/c/d returned one kind of blocker: the
lander trusted a NAME or a PATH it had not proved it owns. This module is
the one place that proof is made; the slices adopt it, it calls nothing in
them. Six things, and nothing else:

1. **Tri-state answers.** Every probe answers :class:`Probe` ``PRESENT``,
   ``ABSENT`` or ``UNKNOWN`` (:class:`Found` carries a value with it). A
   failed or timed-out command, an unreadable or malformed record, a
   symlink where a file should be, a port aimed at another docker daemon —
   all ``UNKNOWN``. Neither :class:`Probe` nor :class:`Found` (nor
   :class:`Removal`) has a truth value: ``if probe:`` raises
   ``TypeError``, so ``UNKNOWN`` can never fall through as "absent".

2. **Creation proof.** An object is journalled as owned only by the call
   that created it, and only when the create itself proves creation:
   :func:`create_file` (``O_CREAT|O_EXCL``), :func:`make_dir` (``mkdir``),
   :func:`create_ref` (``update-ref <ref> <new> <zero-oid>``) and
   :func:`claim_docker` (the returned id, listed back WITH this attempt's
   nonce label on the port's own daemon). A create that fails on "exists"
   journals nothing. Cleanup (:func:`remove_path`, :func:`delete_git_ref`,
   :func:`remove_docker`) acts only on an object this attempt's
   :class:`Journal` holds, addresses it by the recorded identity (inode,
   sha, id) and re-checks that identity immediately before deleting
   (``update-ref -d <ref> <sha>`` makes the ref check atomic).

3. **Paths.** :class:`VerifiedDir` is a directory handle opened once, one
   component at a time with ``O_NOFOLLOW|O_DIRECTORY`` from the trusted
   root, every component under the root owned by the lander and not
   group/other-writable. Every later open, read, create or unlink is
   relative to that fd (``dir_fd=``). A file is ``lstat``-ed first and a
   non-regular one (FIFO, device, socket, symlink) refused without being
   opened; a regular one is opened ``O_NONBLOCK|O_NOFOLLOW``, its fd
   ``fstat``-ed and compared with the ``lstat``, and read within a size
   and a time bound.

4. **Evidence bound to the attempt.** :class:`Attempt` carries a fresh
   128-bit nonce (:func:`job_attempt`) — or, for a launch the executor
   already named, the job's own submit intent (:func:`adopt_attempt`):
   crash recovery (``run_slice._recover_launch``, ``land_slice.reconcile``)
   finds the launch by the executor's ``submit_attempt``, so minting a
   fresh nonce there would lose it; do not "simplify" adoption into
   minting. Evidence is one line ``<nonce> <payload>``
   (:func:`evidence_line`); :func:`read_evidence` answers ``UNKNOWN`` for
   evidence without that nonce or with another attempt's.

   What the nonce is NOT: it is an IDENTITY, not a secret — it is a
   directory name (``td<todo>/<nonce>``) and a docker label anyone who
   can list them reads. It tells this attempt's evidence from another
   attempt's; it does not stop FORGERY by code that can write the
   evidence file. Therefore evidence, journals, records and directory
   registries must never sit under a directory the gate container (the
   candidate's code) has read-write: the verified directories they live in
   are the lander's own (point 3), never a bind-mounted work tree.

5. **Executables and environment.** :func:`pin_executables` resolves the
   tools once, at worker start, to absolute paths owned by root or the
   service account and writable by nobody else (never by the candidate's
   account); :class:`PinnedGit`/:class:`PinnedDocker` run THAT file
   (``executable=``) whatever ``PATH`` says. :func:`child_env` is the one
   builder of a child's environment: an allow-list of names, ``PATH`` from
   the pins, nothing else.

6. **Concurrency (round 6).** No transition is a read followed by an
   unconditional write. Job meta: every key this module owns moves by ONE
   compare-and-set of that key (:class:`MetaPort`, ``ctx.cas_meta``),
   re-read from the committed record (``ctx.meta_now``) — never a
   process-local cache, never ``set_meta``; a job keeps ONE attempt
   (concurrent starts all get the winner; a new one only through
   :func:`restart_attempt`, after :func:`close_journal`). Journal: every
   transition holds an exclusive ``flock`` from its deciding read to its
   fsynced append; one live authority per object. Directories: persistent
   (:func:`ensure_dir`) and journalled (:func:`make_dir`) are kept apart —
   what holds is this: ensure_dir never takes a directory the registry
   (:data:`DIRS_REGISTRY`) lists as an attempt's, and no caller makes a
   persistent directory anywhere but in the ops root (opened with
   ``ops_root=True``) or in a directory carrying :data:`PERSISTENT_MARK`.
   A recursive removal's scan for the mark is the SECOND check. NOT
   guaranteed: the in-directory mark is a plain file, so candidate content
   (a tracked ``.precis-persistent`` in a worktree) can forge it — a gripe
   is filed; the fix direction is persistence recorded in the PARENT's
   registry, not in the directory. Any path that takes an EXISTING
   attempt directory opens it under the parent's registry lock
   (:func:`_open_published`), so it never holds one its creator undoes.
   LOCK ORDER: a directory registry, then a journal (:func:`_mkdir` holds
   the registry lock across its journal record) — never the reverse: no
   journal transition takes a registry lock, and a record's sidecar lock
   (:func:`write_record`) is never held with either (a test reads the
   source for it).

Residuals (POSIX), both open only to the lander's own uid (or root):

* ``unlinkat``: between the final identity re-check and the unlink a
  process with write access to the verified directory could swap the
  name. The directory is the lander's own and writable by nobody else
  (point 3), so only the lander's uid can; the window is one syscall.
* the fetch source (:func:`fetch_via_ops`): git opens the hub and a local
  source BY PATH. The path is verified (every component unreplaceable by
  another account) and its inode re-checked before and after each
  transfer, but that re-check is check-then-use: a swap after the first
  check, put back before the second, is not seen. Only root or the
  lander's uid can make it (git cannot be handed a directory fd
  portably).

What closes both is R-e — separate accounts: the lander runs as an
account no other code on the host (no candidate, no gate container, no
other service) runs as, so "only the lander's uid" means only the lander.
"""

from __future__ import annotations

import enum
import fcntl
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, NoReturn, Protocol

# ---------------------------------------------------------------- 1. tri-state


def _no_truth(self: object) -> NoReturn:
    raise TypeError(
        f"{type(self).__name__} has no truth value: compare it with a member "
        "(UNKNOWN is never ABSENT)"
    )


class Probe(enum.Enum):
    """What a probe saw. ``UNKNOWN`` is its own answer, never ``ABSENT``."""

    PRESENT = "present"
    ABSENT = "absent"
    UNKNOWN = "unknown"

    __bool__ = _no_truth


@dataclass(frozen=True)
class Found[T]:
    """A tri-state answer with the value a ``PRESENT`` answer carries and,
    for ``UNKNOWN``, why."""

    state: Probe
    value: T | None = None
    why: str = ""

    __bool__ = _no_truth

    @staticmethod
    def present(value: T) -> Found[T]:
        return Found(Probe.PRESENT, value)

    @staticmethod
    def absent() -> Found[Any]:
        return Found(Probe.ABSENT)

    @staticmethod
    def unknown(why: str) -> Found[Any]:
        return Found(Probe.UNKNOWN, None, why)


class Removal(enum.Enum):
    """What a cleanup call did. ``GONE``: nothing of ours was there.
    ``REFUSED``: not provably ours right now — left as it was."""

    REMOVED = "removed"
    GONE = "gone"
    REFUSED = "refused"

    __bool__ = _no_truth


# ------------------------------------------------------- 4. the attempt nonce

_NONCE_RE = re.compile(r"[0-9a-f]{32}")

#: The docker label every object a land creates carries (point 2).
NONCE_LABEL = "precis.land.nonce"


@dataclass(frozen=True)
class Attempt:
    """One land attempt: the job it belongs to and its nonce. Persist the
    nonce in trusted job state at launch; a resumed job re-creates its
    Attempt from there, never from a file it is about to judge."""

    todo_id: int
    job_id: int
    nonce: str

    def __post_init__(self) -> None:
        if self.todo_id <= 0 or self.job_id <= 0:
            raise ValueError("an attempt needs positive todo and job ids")
        if not _NONCE_RE.fullmatch(self.nonce):
            raise ValueError("an attempt nonce is 32 lowercase hex digits")

    @classmethod
    def new(cls, todo_id: int, job_id: int) -> Attempt:
        return cls(todo_id, job_id, secrets.token_hex(16))


def evidence_line(attempt: Attempt, payload: str) -> str:
    """The one evidence line a launch writes: ``<nonce> <payload>\\n``."""
    if "\n" in payload or "\r" in payload:
        raise ValueError("evidence payload is one line")
    return f"{attempt.nonce} {payload}\n"


# -------------------------------------------------------------- 3. paths

_NAME_BAD = re.compile(r"[/\x00]")
#: Default read bounds.
MAX_READ = 1 << 20
READ_SECONDS = 5.0
_OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_OPEN_READ = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC


def _check_name(name: str) -> None:
    if not name or name in (".", "..") or _NAME_BAD.search(name):
        raise ValueError(f"not a single path component: {name!r}")


#: The fstat every trust decision reads (tests inject host shapes here).
_fstat: Callable[[int], os.stat_result] = os.fstat


def _trusted_st(st: os.stat_result, uid: int) -> str:
    """Why a directory BELOW the root (a run dir, a fixed-name child such
    as ``land-bindings``) is not the worker's own, else ``""``: it must be
    owned by the worker and not group/other-writable — a name squatted in
    a sticky root by another account is refused, never used. Existing
    0755 run dirs pass; new ones are made 0700."""
    if not stat.S_ISDIR(st.st_mode):
        return "not a directory"
    if st.st_uid != uid:
        return f"owned by uid {st.st_uid}, not the worker ({uid})"
    if st.st_mode & 0o022:
        return f"mode {stat.S_IMODE(st.st_mode):o} is group/other-writable"
    return ""


def _root_component(st: os.stat_result, uid: int) -> str:
    """The trust rule for each component of the canonical root path (the
    coordinator's ruling, from the six hosts' table), ``""`` when trusted:

    1. owned by root or by the worker;
    2. group/other-writable ONLY when root-owned AND sticky (``/tmp``, a
       ``root:root 1777`` ops root);
    3. below such a sticky, writable component the next one is owned by
       the worker or by root: in a sticky directory only its owner (or
       root) can create, rename or remove that entry, so another account
       cannot have put it there.
    Everything the worker then uses below the root passes
    :func:`_trusted_st` (worker-owned, not group/other-writable)."""
    if not stat.S_ISDIR(st.st_mode):
        return "not a directory"
    if st.st_uid not in (0, uid):
        return f"owned by uid {st.st_uid}, neither root nor the worker ({uid})"
    if st.st_mode & 0o022 and not (st.st_uid == 0 and st.st_mode & stat.S_ISVTX):
        return (
            f"mode {stat.S_IMODE(st.st_mode):o} is group/other-writable and not "
            "a root-owned sticky directory"
        )
    return ""


#: The lstat the root resolution reads (tests inject host shapes here).
_lstat: Callable[[str], os.stat_result] = os.lstat

#: Symlink hops a root resolution follows at most.
_MAX_LINKS = 16


def canonical_root(configured: str) -> Found[str]:
    """The ONE resolution of a configured root, at worker start, walked
    component by component WITHOUT a blind ``realpath``: a symlink is
    followed only when it is root-owned and sits in a root-owned directory
    nobody else can write (not even a sticky one) — the platform alias
    ``/var`` → ``/private/var`` and its kin. A symlink anywhere else (an
    ops-root name squatted in a sticky ``/tmp``, a link the worker or
    another account made) is ``UNKNOWN``. A missing component ends the
    walk: the rest is kept as spelled (:meth:`VerifiedDir.open_root`
    answers ``ABSENT``)."""
    if not os.path.isabs(configured):
        return Found.unknown(f"{configured!r}: not an absolute path")
    todo = [p for p in configured.split("/") if p and p != "."]
    if ".." in todo:
        return Found.unknown(f"{configured!r}: '..' in a configured root")
    here = "/"
    hops = 0
    while todo:
        part = todo.pop(0)
        if part == "..":
            # only reachable through a followed link's target
            here = os.path.dirname(here) or "/"
            continue
        nxt = os.path.join(here, part)
        try:
            st = _lstat(nxt)
        except FileNotFoundError:
            return Found.present(os.path.join(nxt, *todo))
        except OSError as exc:
            return Found.unknown(f"{nxt}: {exc.strerror or exc}")
        if not stat.S_ISLNK(st.st_mode):
            here = nxt
            continue
        hops += 1
        if hops > _MAX_LINKS:
            return Found.unknown(f"{nxt}: too many symlinks")
        try:
            parent = _lstat(here)
            target = os.readlink(nxt)
        except OSError as exc:
            return Found.unknown(f"{nxt}: {exc.strerror or exc}")
        if st.st_uid != 0 or parent.st_uid != 0 or parent.st_mode & 0o022:
            return Found.unknown(
                f"{nxt}: a symlink not owned by root in a root-only directory"
            )
        todo = [p for p in target.split("/") if p and p != "."] + todo
        if target.startswith("/"):
            here = "/"
    return Found.present(here)


class VerifiedDir:
    """A directory opened once without following a symlink at any
    component; operations go through its fd. A root from
    :meth:`open_root` passed the root trust rule (it may be a root-owned
    sticky directory such as ``root:root 1777``); a directory from
    :meth:`open_dir` is ``uid``'s and writable by nobody else. Close it
    (or use it as a context manager)."""

    def __init__(self, fd: int, path: str, uid: int) -> None:
        self.fd = fd
        self.path = path
        self.uid = uid
        st = os.fstat(fd)
        self.dev, self.ino = st.st_dev, st.st_ino
        #: Set ONLY by ``open_root(..., ops_root=True)``: this handle is the
        #: configured ops root itself (a persistent directory may be made
        #: directly in it). Any other trusted-chain open leaves it False.
        self.is_root = False

    def __enter__(self) -> VerifiedDir:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    @classmethod
    def open_root(
        cls, path: str, *, uid: int | None = None, ops_root: bool = False
    ) -> Found[VerifiedDir]:
        """The trusted root: its CANONICAL ``path`` (:func:`canonical_root`,
        resolved once at worker start) walked from ``/`` with no symlink
        followed, every component passing the trust rule
        (:func:`_root_component`). ``uid`` defaults to this process's.
        ``UNKNOWN``'s ``why`` is ``"<component>: <reason>"``.

        ``ops_root=True`` — passed ONLY where the configured ops root is
        opened (:func:`create_attempt_dir`, :func:`new_attempt_dir`,
        :func:`ensure_ops_child`; a test lists the call sites; adopters use
        :func:`ensure_ops_child`) — grants :attr:`is_root`, the authority to
        make persistent directories directly in it. Every other
        trusted-chain open (``_still``, ``_worker_repo``,
        :func:`open_parent`, :func:`open_attempt`, :func:`check_root`)
        leaves it unset."""
        uid = os.getuid() if uid is None else uid
        if not os.path.isabs(path) or os.path.normpath(path) != path or "//" in path:
            return Found.unknown(f"{path!r}: not an absolute canonical path")
        parts = [p for p in path.split("/") if p]
        here = "/"
        try:
            fd = os.open("/", _OPEN_DIR)
        except OSError as exc:
            return Found.unknown(f"/: {exc.strerror or exc}")
        try:
            why = _root_component(_fstat(fd), uid)
            for part in parts:
                if why:
                    break
                here = os.path.join(here, part)
                try:
                    nxt = os.open(part, _OPEN_DIR, dir_fd=fd)
                except FileNotFoundError:
                    os.close(fd)
                    return Found.absent()
                except OSError as exc:
                    is_link = stat.S_ISLNK(
                        os.stat(part, dir_fd=fd, follow_symlinks=False).st_mode
                    )
                    why = (
                        "a symlink (canonicalize the root once, at worker start)"
                        if is_link
                        else (exc.strerror or str(exc))
                    )
                    break
                os.close(fd)
                fd = nxt
                why = _root_component(_fstat(fd), uid)
        except OSError as exc:
            why = exc.strerror or str(exc)
        if why:
            os.close(fd)
            return Found.unknown(f"{here}: {why}")
        handle = cls(fd, path, uid)
        handle.is_root = ops_root
        return Found.present(handle)

    def open_dir(self, rel: str) -> Found[VerifiedDir]:
        """A subdirectory, ``rel`` walked one component at a time relative
        to this handle: no ``..``, no ``.``, no absolute path, no symlink,
        and every component checked like the root. ``rel`` empty is this
        directory itself, held to the same below-the-root rule (a
        root-owned sticky root is not a directory to use as one's own)."""
        parts = rel.split("/") if rel else []
        for part in parts:
            _check_name(part)
        fd = os.dup(self.fd)
        try:
            if not parts:
                why = _trusted_st(_fstat(fd), self.uid)
                if why:
                    os.close(fd)
                    return Found.unknown(f"{self.path}: {why}")
            for part in parts:
                nxt = os.open(part, _OPEN_DIR, dir_fd=fd)
                os.close(fd)
                fd = nxt
                why = _trusted_st(_fstat(fd), self.uid)
                if why:
                    os.close(fd)
                    return Found.unknown(f"{self.path}/{rel}: {why}")
        except FileNotFoundError:
            os.close(fd)
            return Found.absent()
        except OSError as exc:
            os.close(fd)
            return Found.unknown(f"{self.path}/{rel}: {exc.strerror or exc}")
        return Found.present(
            VerifiedDir(fd, f"{self.path}/{rel}".rstrip("/"), self.uid)
        )

    def stat_entry(self, name: str) -> Found[os.stat_result]:
        """``lstat`` of ``name`` in this directory (no follow)."""
        _check_name(name)
        try:
            return Found.present(os.stat(name, dir_fd=self.fd, follow_symlinks=False))
        except FileNotFoundError:
            return Found.absent()
        except OSError as exc:
            return Found.unknown(f"{name}: {exc.strerror or exc}")

    def read_regular(
        self,
        name: str,
        *,
        max_bytes: int = MAX_READ,
        seconds: float = READ_SECONDS,
        owners: Iterable[int] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> Found[bytes]:
        """The bytes of regular file ``name``: ``ABSENT`` when there is
        none; ``UNKNOWN`` for a symlink, FIFO, device, socket or directory
        (refused from its ``lstat``, never opened), a file swapped between
        the ``lstat`` and the open, an owner not in ``owners`` (default:
        this handle's uid), a file writable by group or others (another
        account could rewrite it in place), more than ``max_bytes``, or a
        read still going after ``seconds``. The time bound is checked
        between chunk reads: a single ``read(2)`` the kernel blocks is not
        interrupted (regular files on a local disk do not block; FIFOs and
        devices are never opened)."""
        seen = self.stat_entry(name)
        if seen.state is not Probe.PRESENT:
            return Found(seen.state, None, seen.why)
        assert seen.value is not None
        st = seen.value
        allowed = frozenset(owners) if owners is not None else frozenset({self.uid})
        if not stat.S_ISREG(st.st_mode):
            return Found.unknown(f"{name}: not a regular file")
        if st.st_uid not in allowed:
            return Found.unknown(f"{name}: owned by uid {st.st_uid}")
        if st.st_mode & 0o022:
            return Found.unknown(f"{name}: writable by group or others")
        if st.st_size > max_bytes:
            return Found.unknown(f"{name}: {st.st_size} bytes > {max_bytes}")
        try:
            fd = os.open(name, _OPEN_READ, dir_fd=self.fd)
        except FileNotFoundError:
            return Found.unknown(f"{name}: vanished after its lstat")
        except OSError as exc:
            return Found.unknown(f"{name}: {exc.strerror or exc}")
        try:
            got = os.fstat(fd)
            if (got.st_dev, got.st_ino) != (st.st_dev, st.st_ino) or not stat.S_ISREG(
                got.st_mode
            ):
                return Found.unknown(f"{name}: swapped between lstat and open")
            if got.st_uid not in allowed or got.st_mode & 0o022:
                return Found.unknown(f"{name}: not the owner's alone once opened")
            deadline = clock() + seconds
            chunks: list[bytes] = []
            size = 0
            while True:
                if clock() > deadline:
                    return Found.unknown(f"{name}: read exceeded {seconds}s")
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    return Found.unknown(f"{name}: grew past {max_bytes} bytes")
                chunks.append(chunk)
            return Found.present(b"".join(chunks))
        except OSError as exc:
            return Found.unknown(f"{name}: {exc.strerror or exc}")
        finally:
            os.close(fd)


def _rel_parts(rel: str) -> list[str]:
    parts = rel.split("/") if rel else []
    for part in parts:
        _check_name(part)
    return parts


def open_parent(
    root: str, path: str, *, aliases: Iterable[str] = (), uid: int | None = None
) -> Found[tuple[VerifiedDir, str]]:
    """The verified directory holding ``path`` and its leaf name. ``root``
    is the CANONICAL root; ``path`` must sit under it, spelled with the
    canonical root or with one of ``aliases`` (a configured spelling such as
    ``/var/…`` for ``/private/var/…``) — an alias counts only when it
    resolves to ``root`` itself. Below the root: no ``..``, no ``.``, no
    empty component, no symlink at any component. The caller closes the
    handle. A path outside the root, or malformed, is ``UNKNOWN``."""
    rel: str | None = None
    for prefix in (root, *aliases):
        if prefix != root and canonical_root(prefix).value != root:
            # resolved by the ROOT rule (only root's links in root-only
            # dirs are followed), never a blind realpath
            continue
        if path.startswith(prefix.rstrip("/") + "/"):
            rel = path[len(prefix.rstrip("/")) + 1 :]
            break
    if not rel:
        return Found.unknown(f"{path!r} is not a path under the root {root!r}")
    parts = rel.split("/")
    try:
        _rel_parts(rel)
    except ValueError as exc:
        return Found.unknown(f"{path!r}: {exc}")
    top = VerifiedDir.open_root(root, uid=uid)
    if top.state is not Probe.PRESENT or top.value is None:
        return Found(top.state, None, top.why)
    with top.value as base:
        parent = base.open_dir("/".join(parts[:-1]))
    if parent.state is not Probe.PRESENT or parent.value is None:
        return Found(parent.state, None, parent.why)
    return Found.present((parent.value, parts[-1]))


def open_attempt(
    root: str, parent_rel: str, attempt: Attempt, *, uid: int | None = None
) -> Found[VerifiedDir]:
    """This attempt's run directory, ``<root>/<parent_rel>/<nonce>``: the
    directory NAME is the nonce, so another attempt's run dir is never
    opened. ``ABSENT`` before :func:`create_attempt_dir` made it — or when
    its creator undid it: the run dir is opened under the parent's
    registry lock (:func:`_open_published`), so an adopter never holds a
    directory its creator is about to remove."""
    try:
        parts = _rel_parts(parent_rel)
    except ValueError as exc:
        return Found.unknown(str(exc))
    top = VerifiedDir.open_root(root, uid=uid)
    if top.state is not Probe.PRESENT or top.value is None:
        return Found(top.state, None, top.why)
    with top.value as base:
        if not parts:
            return _open_published(base, attempt.nonce)
        parent = base.open_dir("/".join(parts))
    if parent.state is not Probe.PRESENT or parent.value is None:
        return Found(parent.state, None, parent.why)
    with parent.value as pdir:
        return _open_published(pdir, attempt.nonce)


def _make_attempt_dir(journal: Journal, parent: VerifiedDir) -> Found[VerifiedDir]:
    """Create the journal's attempt's run directory, named by its nonce,
    exclusively (0700) in ``parent`` and journal it; the open handle on the
    very inode created. A name that exists is ``UNKNOWN`` (never adopted
    here — :func:`create_attempt_dir` applies the adopt rule)."""
    return _attempt_dir(journal, parent)[0]


def _attempt_dir(
    journal: Journal, parent: VerifiedDir
) -> tuple[Found[VerifiedDir], bool]:
    """:func:`_make_attempt_dir`, and whether the name already EXISTED
    (``mkdir`` answered ``EEXIST``: nothing created, the caller may apply
    the adopt rule) — kept apart from a create that failed after it made
    the directory (not journalled, swapped, …), which is never adopted."""
    owned, existed = _mkdir(journal, parent, journal.attempt.nonce)
    if owned is None:
        why = "exists" if existed else "not created"
        return Found.unknown(f"{parent.path}/{journal.attempt.nonce}: {why}"), existed
    got = parent.open_dir(owned.name)
    if got.state is Probe.PRESENT and got.value is not None:
        if (got.value.dev, got.value.ino) == (owned.dev, owned.ino):
            return got, False
        got.value.close()
        return Found.unknown(f"{parent.path}/{owned.name}: swapped after create"), False
    return Found(got.state, None, got.why), False


# ---------------------------------------------------------------- journal


@dataclass(frozen=True)
class OwnedPath:
    """A file or directory this attempt created: the verified directory
    (path and inode) and the entry's own inode."""

    dir: str
    dir_dev: int
    dir_ino: int
    name: str
    dev: int
    ino: int
    is_dir: bool


@dataclass(frozen=True)
class OwnedRef:
    """A ref this attempt created, at the sha it created it with."""

    git_dir: str
    ref: str
    sha: str


@dataclass(frozen=True)
class OwnedDocker:
    """A docker object this attempt created, on the daemon at ``endpoint``,
    with the ``key=value`` label that proves it ours (this attempt's nonce
    label, or the compose project label of a nonce-bearing project) —
    re-checked by recorded id before removal."""

    endpoint: str
    kind: str
    ident: str
    label: str


@dataclass(frozen=True)
class OwnedWorktree:
    """A git worktree this attempt added into a directory it created
    (``tree``, journalled by :func:`make_dir`), and git's admin entry for
    it: ``<admin_dir>/<entry>`` (``<common git dir>/worktrees/<id>``), by
    inode."""

    tree_dir: str
    tree_dir_dev: int
    tree_dir_ino: int
    tree_name: str
    tree_dev: int
    tree_ino: int
    admin_dir: str
    admin_dev: int
    admin_ino: int
    entry: str
    entry_dev: int
    entry_ino: int


Owned = OwnedPath | OwnedRef | OwnedDocker | OwnedWorktree
_KINDS: dict[str, Any] = {
    "path": OwnedPath,
    "ref": OwnedRef,
    "docker": OwnedDocker,
    "worktree": OwnedWorktree,
}


#: Journal field annotations (strings under ``from __future__``) → type.
_FIELD_TYPES: dict[str, type] = {"str": str, "int": int, "bool": bool}


def _kind_of(owned: Owned) -> str:
    return {v: k for k, v in _KINDS.items()}[type(owned)]


#: How long a journal or directory-registry transition waits for its
#: EXCLUSIVE lock before it refuses.
LOCK_SECONDS = 10.0
_LOCKED_OPEN = (
    os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
)


def _flock(fd: int, seconds: float) -> str:
    """Take an EXCLUSIVE ``flock`` on ``fd`` within ``seconds``; ``""`` when
    held, else why not. A filesystem that cannot lock (``flock`` answers
    anything but "would block": ``EOPNOTSUPP``, ``ENOLCK``, ``EINVAL`` …)
    REFUSES — a transition never proceeds unlocked."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return ""
        except BlockingIOError:
            if time.monotonic() > deadline:
                return f"lock not taken within {seconds}s"
            time.sleep(0.005)
        except OSError as exc:
            return f"this filesystem gives no exclusive lock ({exc.strerror or exc})"


class _Locked:
    """A worker-owned regular file, open and EXCLUSIVELY locked: read and
    appended through this very fd, so what was checked is what is written."""

    def __init__(self, fd: int, max_bytes: int) -> None:
        self.fd = fd
        self.max_bytes = max_bytes

    def read(self) -> bytes | None:
        """The whole file, ``None`` when unreadable or over the bound."""
        try:
            size = os.fstat(self.fd).st_size
            if size > self.max_bytes:
                return None
            chunks: list[bytes] = []
            got = 0
            while got < size:
                chunk = os.pread(self.fd, size - got, got)
                if not chunk:
                    break
                chunks.append(chunk)
                got += len(chunk)
            return b"".join(chunks)
        except OSError:
            return None

    def append(self, *entries: dict[str, Any]) -> bool:
        """Append ``entries`` as ONE write (one line each), fsynced —
        refused (``False``, nothing written) when the file would grow past
        its read limit: an append never turns a readable file into one
        every later read answers ``UNKNOWN`` for."""
        data = "".join(json.dumps(e, sort_keys=True) + "\n" for e in entries)
        raw = data.encode("utf-8")
        try:
            if os.fstat(self.fd).st_size + len(raw) > self.max_bytes:
                return False
            if os.write(self.fd, raw) != len(raw):
                return False
            os.fsync(self.fd)
        except OSError:
            return False
        return True


@contextmanager
def _locked(vdir: VerifiedDir, name: str, max_bytes: int) -> Iterator[_Locked | None]:
    """``name`` in ``vdir`` (created 0600 if absent) under an EXCLUSIVE
    lock held for the ``with`` block, or ``None`` — refuse — when it is not
    the worker's own regular file (the handle's ``uid``, or this very
    process's — the one that creates and locks it; the same account in
    service), is group/other-writable, or cannot be locked within
    :data:`LOCK_SECONDS`."""
    try:
        fd = os.open(name, _LOCKED_OPEN, 0o600, dir_fd=vdir.fd)
    except OSError:
        yield None
        return
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid not in (vdir.uid, os.geteuid())
            or st.st_mode & 0o022
            or _flock(fd, LOCK_SECONDS)
        ):
            yield None
            return
        yield _Locked(fd, max_bytes)
    finally:
        os.close(fd)  # releases the lock


class Journal:
    """This attempt's append-only record of what it created, in a
    :class:`VerifiedDir`: ``td<todo>-j<job>.owned.jsonl``, one JSON object
    per line, each carrying the attempt's nonce. Only entries with THIS
    attempt's nonce count; one malformed line makes the whole journal
    ``UNKNOWN`` (cleanup then removes nothing). The file must be the
    worker's and writable by nobody else. Line types:

    * an owned object (``path``, ``ref``, ``docker``, ``worktree``) —
      appended only by the creating call in this module; a ``worktree``
      line may carry ``retires`` (the ``path`` authority it replaces, in
      the same line);
    * ``done`` — that object's removal authority is CONSUMED (written
      before the removal acts, so a retried cleanup cannot remove a later
      object that happens to reuse the identity);
    * ``begin`` — an adoption point: nothing under this nonce before it
      counts (at most one per nonce: a later adoption finds it and adds
      none, so nothing recorded after the first is ever hidden);
    * ``vacant`` / ``claimed`` — a compose project proved empty for this
      attempt, and that proof consumed by :func:`claim_compose`;
    * ``closed`` — the attempt is over: nothing live, nothing more can be
      recorded (:func:`restart_attempt` needs it).

    CONCURRENCY: every transition — record, consume (``done``), ``begin``,
    a vacancy and its claim, ``closed`` — runs under an EXCLUSIVE ``flock``
    on the journal file, held from the read that decides to the fsynced
    append, both through the same fd (:func:`_locked`). ONE live authority
    per object: a repeated record of a live object appends nothing, an
    upgrade retires what it replaces in the same line. No lock (another
    process holds it past :data:`LOCK_SECONDS`, or the filesystem has
    none) → the transition REFUSES. Only this module writes it."""

    MAX_BYTES = 1 << 20

    def __init__(self, vdir: VerifiedDir, attempt: Attempt) -> None:
        self.vdir = vdir
        self.attempt = attempt
        self.name = f"td{attempt.todo_id}-j{attempt.job_id}.owned.jsonl"

    # ----------------------------------------------------- reading

    def _parse(self, raw: bytes) -> Found[list[dict[str, Any]]]:
        """Every line of THIS nonce from its adoption point on (the
        ``begin`` line first, if any)."""
        out: list[dict[str, Any]] = []
        try:
            for line in raw.decode("utf-8").splitlines():
                entry = json.loads(line)
                if not isinstance(entry, dict):
                    return Found.unknown(f"{self.name}: a line is not an object")
                if entry.get("nonce") != self.attempt.nonce:
                    continue
                if entry.get("type") == "begin":
                    out.clear()
                out.append(entry)
        except ValueError as exc:
            return Found.unknown(f"{self.name}: malformed ({exc})")
        return Found.present(out)

    def _lines(self) -> Found[list[dict[str, Any]]]:
        """:meth:`_parse` of the file as it is now (an unlocked read: for
        answers, never for a transition)."""
        raw = self.vdir.read_regular(self.name, max_bytes=self.MAX_BYTES)
        if raw.state is not Probe.PRESENT:
            if raw.state is Probe.ABSENT:
                return Found.present([])
            return Found(raw.state, None, raw.why)
        assert raw.value is not None
        return self._parse(raw.value)

    @staticmethod
    def _owned_of(kind: object, obj: object) -> Owned:
        cls = _KINDS.get(str(kind))
        if cls is None or not isinstance(obj, dict):
            raise ValueError("an entry of unknown type")
        item = cls(**obj)
        for f in fields(item):
            if type(getattr(item, f.name)) is not _FIELD_TYPES[str(f.type)]:
                raise ValueError(f"a mistyped {f.name}")
        return item

    def _live(self, lines: list[dict[str, Any]]) -> list[Owned]:
        """The live authorities ``lines`` grant: each object once, minus
        what a ``done`` consumed or an upgrade retired (raises on a
        malformed entry)."""
        out: list[Owned] = []
        for entry in lines:
            kind = entry.get("type")
            if kind in ("begin", "vacant", "claimed", "closed"):
                continue
            if kind == "done":
                gone = self._owned_of(entry.get("of"), entry.get("obj"))
                if gone in out:
                    out.remove(gone)
                continue
            if "retires" in entry:
                old = entry["retires"]
                if not isinstance(old, dict):
                    raise ValueError("a malformed retires")
                gone = self._owned_of(old.get("of"), old.get("obj"))
                if gone in out:
                    out.remove(gone)
            item = self._owned_of(kind, entry.get("obj"))
            if item not in out:
                out.append(item)
        return out

    def entries(self) -> Found[list[Owned]]:
        """This attempt's LIVE entries: recorded after its adoption point,
        removal authority not yet consumed (``ABSENT``: no journal yet)."""
        raw = self.vdir.stat_entry(self.name)
        if raw.state is Probe.ABSENT:
            return Found.absent()
        lines = self._lines()
        if lines.state is not Probe.PRESENT:
            return Found(lines.state, None, lines.why)
        try:
            return Found.present(self._live(lines.value or []))
        except (ValueError, TypeError) as exc:
            return Found.unknown(f"{self.name}: malformed ({exc})")

    def holds(self, owned: Owned) -> Probe:
        """``PRESENT``: this attempt recorded exactly ``owned`` and has not
        consumed its removal authority."""
        got = self.entries()
        if got.state is Probe.UNKNOWN:
            return Probe.UNKNOWN
        return Probe.PRESENT if owned in (got.value or []) else Probe.ABSENT

    def closed(self) -> Probe:
        """``PRESENT``: this attempt's journal is CLOSED (:meth:`_close`)."""
        lines = self._lines()
        if lines.state is not Probe.PRESENT:
            return Probe.UNKNOWN
        return (
            Probe.PRESENT
            if any(e.get("type") == "closed" for e in lines.value or [])
            else Probe.ABSENT
        )

    # ------------------------------------------------- transitions

    @contextmanager
    def _txn(self) -> Iterator[tuple[_Locked, list[dict[str, Any]]] | None]:
        """The locked journal and this nonce's lines as read UNDER the lock;
        ``None`` (refuse) when it cannot be locked or read."""
        with _locked(self.vdir, self.name, self.MAX_BYTES) as held:
            if held is None:
                yield None
                return
            raw = held.read()
            lines = None if raw is None else self._parse(raw)
            if lines is None or lines.state is not Probe.PRESENT:
                yield None
                return
            yield held, lines.value or []

    def _line(self, entry: dict[str, Any]) -> dict[str, Any]:
        return {**entry, "nonce": self.attempt.nonce}

    def _consumed(self, lines: list[dict[str, Any]], owned: Owned) -> bool:
        """This attempt consumed ``owned``'s authority at some point."""
        for entry in lines:
            if entry.get("type") != "done":
                continue
            try:
                if self._owned_of(entry.get("of"), entry.get("obj")) == owned:
                    return True
            except (ValueError, TypeError):
                return True  # unreadable: never grant on it
        return False

    @staticmethod
    def _is_closed(lines: list[dict[str, Any]]) -> bool:
        return any(e.get("type") == "closed" for e in lines)

    def _record(
        self,
        owned: Owned,
        *,
        retires: Owned | None = None,
        prove: Callable[[], bool] | None = None,
    ) -> bool:
        """Record ``owned`` (under the lock). Idempotent: a live ``owned``
        appends nothing. ``retires``: the authority ``owned`` replaces — it
        must be live (or ``owned`` already is) and goes in the SAME line, so
        there is never a moment with both or neither. ``prove`` (a claim):
        the proof that the object is ours runs INSIDE the locked step, and
        an object whose authority this attempt already CONSUMED is never
        recorded again (a stale claim cannot resurrect it across another
        call's consume). ``False``: not written (closed journal, unreadable,
        no lock, consumed, unproved) — the caller must then not count on
        cleaning the object up."""
        with self._txn() as txn:
            if txn is None:
                return False
            held, lines = txn
            if self._is_closed(lines):
                return False
            try:
                live = self._live(lines)
            except (ValueError, TypeError):
                return False
            if prove is not None:
                # the proof runs BEFORE the idempotent answer: a live entry
                # whose object no longer proves ours (relabelled, daemon
                # down) is not handed back as owned
                if self._consumed(lines, owned) or not prove():
                    return False
            if owned in live:
                return True
            entry: dict[str, Any] = {"type": _kind_of(owned), "obj": asdict(owned)}
            if retires is not None:
                if retires not in live:
                    return False
                entry["retires"] = {"of": _kind_of(retires), "obj": asdict(retires)}
            return held.append(self._line(entry))

    def _take(self, owned: Owned) -> bool:
        """Hold-and-consume, ONE locked step: ``True`` only when ``owned`` is
        live and its ``done`` line is durably written — the removal may act.
        Of two concurrent takers exactly one gets ``True``."""
        with self._txn() as txn:
            if txn is None:
                return False
            held, lines = txn
            try:
                live = self._live(lines)
            except (ValueError, TypeError):
                return False
            if owned not in live:
                return False
            return held.append(
                self._line(
                    {"type": "done", "obj": asdict(owned), "of": _kind_of(owned)}
                )
            )

    def _begin(self) -> bool:
        """Ensure this nonce's adoption point (under the lock): appended only
        if there is none, so a repeated adoption (a stale context, a resume,
        a concurrent adopter) never hides what was recorded after the first
        one (:func:`adopt_attempt`, rule 4)."""
        with self._txn() as txn:
            if txn is None:
                return False
            held, lines = txn
            if any(e.get("type") == "begin" for e in lines):
                return True
            return held.append(self._line({"type": "begin"}))

    def _vacant(self, project: str, endpoint: str) -> bool:
        """Record a proven-empty compose project (under the lock)."""
        with self._txn() as txn:
            if txn is None:
                return False
            held, lines = txn
            if self._is_closed(lines):
                return False
            return held.append(
                self._line({"type": "vacant", "project": project, "endpoint": endpoint})
            )

    def _claim_vacancy(self, project: str, endpoint: str) -> bool:
        """Consume this attempt's open vacancy of ``project`` on
        ``endpoint`` (ONE locked step): of two concurrent claims exactly one
        gets ``True``."""
        with self._txn() as txn:
            if txn is None:
                return False
            held, lines = txn
            if self._is_closed(lines):
                return False
            open_vacancy = False
            for entry in lines:
                if entry.get("project") != project or entry.get("endpoint") != endpoint:
                    continue
                if entry.get("type") == "vacant":
                    open_vacancy = True
                elif entry.get("type") == "claimed":
                    open_vacancy = False
            if not open_vacancy:
                return False
            return held.append(
                self._line(
                    {"type": "claimed", "project": project, "endpoint": endpoint}
                )
            )

    def _close(self) -> bool:
        """CLOSE this attempt's journal (under the lock): only when nothing
        is live any more — every object removed or its authority consumed.
        Idempotent."""
        with self._txn() as txn:
            if txn is None:
                return False
            held, lines = txn
            if self._is_closed(lines):
                return True
            try:
                if self._live(lines):
                    return False
            except (ValueError, TypeError):
                return False
            return held.append(self._line({"type": "closed"}))


def close_journal(journal: Journal) -> bool:
    """Close an attempt that has nothing live left (every owned object
    removed, or its authority consumed). ``False``: something is still
    live, or the journal cannot be locked or read. A closed journal records
    nothing more; :func:`restart_attempt` needs the old attempt's closed."""
    return journal._close()


# ------------------------------------------------- 2. creation proof: paths


def create_file(
    journal: Journal, vdir: VerifiedDir, name: str, data: bytes, mode: int = 0o600
) -> OwnedPath | None:
    """Create ``name`` exclusively in ``vdir``, write ``data`` and journal
    it. ``None`` — nothing journalled — when it already existed (whoever
    made it) or could not be created or recorded (what this call created is
    removed again)."""
    _check_free_name(name)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(name, flags, mode, dir_fd=vdir.fd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
    except OSError:
        # No identity to re-check a removal against: left in place.
        os.close(fd)
        return None
    owned = OwnedPath(vdir.path, vdir.dev, vdir.ino, name, st.st_dev, st.st_ino, False)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
    except OSError:
        os.close(fd)
        # Created by this call (O_EXCL) but not usable: removed again, by
        # the inode it was created with — never by the name alone.
        _undo(vdir, name, owned.dev, owned.ino, False)
        return None
    os.close(fd)
    if not journal._record(owned):
        _undo(vdir, name, owned.dev, owned.ino, False)
        return None
    return owned


#: Persistent and journalled directories are DISJOINT by construction:
#: every :func:`make_dir` registers the inode it made, under the parent's
#: registry lock, in ``<parent>/.precis-dirs.jsonl``; every
#: :func:`ensure_dir` directory carries the marker file
#: ``.precis-persistent``. ensure_dir refuses a registered (journalled)
#: directory; a recursive removal refuses a tree holding a marker. Both
#: names are reserved: no create here makes them.
DIRS_REGISTRY = ".precis-dirs.jsonl"
PERSISTENT_MARK = ".precis-persistent"
_RESERVED = frozenset({DIRS_REGISTRY, PERSISTENT_MARK})


def _check_free_name(name: str) -> None:
    _check_name(name)
    if name in _RESERVED:
        raise ValueError(f"{name!r} is reserved")


def _mkdir(
    journal: Journal, vdir: VerifiedDir, name: str
) -> tuple[OwnedPath | None, bool]:
    """``mkdir`` ``name`` 0700 in ``vdir``, registered as journalled (under
    the registry lock, so :func:`ensure_dir` can never take it) and then
    journalled. ``(owned, False)`` when made; ``(None, True)`` when the name
    EXISTED (``EEXIST``: nothing made); ``(None, False)`` on any other
    failure (what this call made is removed again by its inode)."""
    _check_free_name(name)
    with _locked(vdir, DIRS_REGISTRY, Journal.MAX_BYTES) as reg:
        if reg is None:
            return None, False
        try:
            os.mkdir(name, 0o700, dir_fd=vdir.fd)
        except FileExistsError:
            return None, True
        except OSError:
            return None, False
        try:
            st = os.stat(name, dir_fd=vdir.fd, follow_symlinks=False)
        except OSError:
            return None, False
        if _trusted_st(st, vdir.uid):
            # Not provably the directory this call made (a swap between the
            # mkdir and the stat): left alone, never removed.
            return None, False
        owned = OwnedPath(
            vdir.path, vdir.dev, vdir.ino, name, st.st_dev, st.st_ino, True
        )
        if not reg.append({"name": name, "dev": st.st_dev, "ino": st.st_ino}):
            _undo(vdir, name, owned.dev, owned.ino, True)
            return None, False
        # Still under the registry lock (LOCK ORDER: registry, then
        # journal): until the record succeeded or the directory was undone,
        # no other caller can see EEXIST for a directory about to vanish.
        if not journal._record(owned):
            _undo(vdir, name, owned.dev, owned.ino, True)
            return None, False
    return owned, False


def make_dir(journal: Journal, vdir: VerifiedDir, name: str) -> OwnedPath | None:
    """``mkdir`` ``name`` (mode 0700) in ``vdir`` and journal it; ``None``
    on "exists" or any failure (see :func:`create_file`). A ``git worktree
    add`` or ``_init_bare`` that accepts an existing directory runs INTO
    the directory this proved. The directory is registered as journalled:
    :func:`ensure_dir` never takes it as persistent."""
    return _mkdir(journal, vdir, name)[0]


def _undo(vdir: VerifiedDir, name: str, dev: int, ino: int, is_dir: bool) -> None:
    try:
        st = os.stat(name, dir_fd=vdir.fd, follow_symlinks=False)
        if (st.st_dev, st.st_ino) != (dev, ino):
            return
        if is_dir:
            os.rmdir(name, dir_fd=vdir.fd)
        else:
            os.unlink(name, dir_fd=vdir.fd)
    except OSError:
        return


def _holds_persistent(vdir: VerifiedDir, name: str) -> Probe:
    """Whether the tree at ``name`` (fd-relative, links never followed)
    holds a persistent directory (:data:`PERSISTENT_MARK`) anywhere —
    ``UNKNOWN`` when any of it cannot be walked."""
    failed: list[OSError] = []
    try:
        for _dir, _subdirs, files, _fd in os.fwalk(
            name, dir_fd=vdir.fd, follow_symlinks=False, onerror=failed.append
        ):
            if PERSISTENT_MARK in files:
                return Probe.PRESENT
    except OSError:
        return Probe.UNKNOWN
    return Probe.UNKNOWN if failed else Probe.ABSENT


def _same_entry(vdir: VerifiedDir, owned: OwnedPath) -> Probe:
    """``PRESENT``: ``owned.name`` is still that inode, of that type;
    ``ABSENT``: nothing there; ``UNKNOWN``: something else."""
    seen = vdir.stat_entry(owned.name)
    if seen.state is not Probe.PRESENT or seen.value is None:
        return seen.state
    st = seen.value
    if (st.st_dev, st.st_ino) != (owned.dev, owned.ino):
        return Probe.UNKNOWN
    kind_ok = stat.S_ISDIR(st.st_mode) if owned.is_dir else stat.S_ISREG(st.st_mode)
    return Probe.PRESENT if kind_ok else Probe.UNKNOWN


def remove_path(journal: Journal, vdir: VerifiedDir, owned: OwnedPath) -> Removal:
    """Remove a journalled file or directory (a directory with everything
    in it, fd-relative and without following links): only when this
    attempt's journal holds it, ``vdir`` is the very directory it was made
    in, the entry there now is the same inode of the same type, and — for
    a directory — nothing in the tree is a persistent directory
    (:func:`ensure_dir`). The removal authority is consumed (journalled
    ``done``, under the journal lock) BEFORE acting, so a retry or a
    concurrent cleanup never acts twice: a second call answers
    ``REFUSED``. The identity is re-checked right after the consume,
    adjacent to the unlink."""
    if journal.holds(owned) is not Probe.PRESENT:
        return Removal.REFUSED
    if (vdir.path, vdir.dev, vdir.ino) != (owned.dir, owned.dir_dev, owned.dir_ino):
        return Removal.REFUSED
    now = _same_entry(vdir, owned)
    if now is Probe.ABSENT:
        return Removal.GONE if journal._take(owned) else Removal.REFUSED
    if now is not Probe.PRESENT:
        return Removal.REFUSED
    if owned.is_dir and (
        not shutil.rmtree.avoids_symlink_attacks
        or _holds_persistent(vdir, owned.name) is not Probe.ABSENT
    ):
        return Removal.REFUSED
    if not journal._take(owned):
        return Removal.REFUSED
    if _same_entry(vdir, owned) is not Probe.PRESENT:
        return Removal.REFUSED
    try:
        if owned.is_dir:
            shutil.rmtree(owned.name, dir_fd=vdir.fd)
        else:
            os.unlink(owned.name, dir_fd=vdir.fd)
    except OSError:
        return Removal.REFUSED
    return Removal.REMOVED


# ---------------------------------------------------- 4. evidence and records


def read_evidence(
    vdir: VerifiedDir, name: str, attempt: Attempt, *, max_bytes: int = 4096
) -> Found[str]:
    """The payload of evidence file ``name`` (see :func:`evidence_line`).
    ``ABSENT``: not written yet. ``UNKNOWN``: not a bounded regular file,
    not one line, no nonce, or another attempt's nonce."""
    raw = vdir.read_regular(name, max_bytes=max_bytes)
    if raw.state is not Probe.PRESENT:
        return Found(raw.state, None, raw.why)
    assert raw.value is not None
    try:
        text = raw.value.decode("utf-8")
    except UnicodeDecodeError:
        return Found.unknown(f"{name}: not UTF-8")
    line, _, rest = text.partition("\n")
    nonce, sep, payload = line.partition(" ")
    if rest or not text.endswith("\n") or not sep or not _NONCE_RE.fullmatch(nonce):
        return Found.unknown(f"{name}: not one nonce-bearing evidence line")
    if not secrets.compare_digest(nonce, attempt.nonce):
        return Found.unknown(f"{name}: another attempt's evidence")
    return Found.present(payload)


#: The largest record :func:`read_record` reads (and :func:`write_record`
#: writes: never one its reader would answer ``UNKNOWN`` for).
RECORD_MAX = 65536


def read_record(
    vdir: VerifiedDir, name: str, *, max_bytes: int = RECORD_MAX
) -> Found[dict[str, Any]]:
    """A persisted JSON-object record (7a-3a's harness binding):
    ``ABSENT`` when there is none; ``UNKNOWN`` — an INVALID record, which
    refuses — for a symlink, a non-regular file, bad UTF-8/JSON or a
    non-object; ``PRESENT`` with the object."""
    raw = vdir.read_regular(name, max_bytes=max_bytes)
    if raw.state is not Probe.PRESENT:
        return Found(raw.state, None, raw.why)
    assert raw.value is not None
    try:
        data = json.loads(raw.value.decode("utf-8"))
    except ValueError as exc:
        return Found.unknown(f"{name}: not JSON ({exc})")
    if not isinstance(data, dict):
        return Found.unknown(f"{name}: not an object")
    return Found.present(data)


def _record_lock(name: str) -> str:
    """The sidecar a record's writers lock (never the record itself, which
    is replaced by rename)."""
    return f".lock.{name}"


def write_record(
    vdir: VerifiedDir,
    name: str,
    data: Mapping[str, Any],
    *,
    expect: Mapping[str, Any] | None = None,
) -> bool:
    """Write record ``name`` as ``data`` — a compare-and-set: only while
    the record is exactly ``expect`` (``None``: there is none yet), never
    over an ``UNKNOWN`` one (an invalid record is evidence and stays as it
    was). ``False`` when the record is not ``expect`` (another writer came
    first: re-read it), is ``UNKNOWN``, or the write fails.

    The whole step — the first read, the exclusive temp file, the last
    read, the rename within the handle — runs under an EXCLUSIVE lock on
    the sidecar :func:`_record_lock` (:func:`_locked`; no lock → ``False``),
    so of two writers from the same ``expect`` exactly one lands. The last
    read is the step right before the rename: a record turned ``UNKNOWN``
    by anything that does not take the lock is not replaced, up to the one
    syscall to the rename. A payload over :data:`RECORD_MAX` (what
    :func:`read_record` reads) is refused before anything is written."""
    _check_name(name)
    try:
        encoded = json.dumps(dict(data), sort_keys=True).encode("utf-8")
    except (TypeError, ValueError):
        return False
    if len(encoded) > RECORD_MAX:
        return False
    with _locked(vdir, _record_lock(name), 64) as held:
        if held is None:
            return False
        if not _record_is(vdir, name, expect):
            return False
        tmp = f".{name}.{secrets.token_hex(8)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(tmp, flags, 0o600, dir_fd=vdir.fd)
        except OSError:
            return False
        try:
            st = os.fstat(fd)
        except OSError:
            os.close(fd)
            return False
        try:
            ok = os.write(fd, encoded) == len(encoded)
        except OSError:
            ok = False
        finally:
            os.close(fd)
        if ok:
            # The temp file is renamed only while it is still the inode this
            # call created, and only while the record still is ``expect`` —
            # checked LAST (see the module docstring's residual).
            seen = vdir.stat_entry(tmp)
            if (
                seen.state is Probe.PRESENT
                and seen.value is not None
                and (seen.value.st_dev, seen.value.st_ino) == (st.st_dev, st.st_ino)
                and _record_is(vdir, name, expect)
            ):
                try:
                    os.rename(tmp, name, src_dir_fd=vdir.fd, dst_dir_fd=vdir.fd)
                    return True
                except OSError:
                    pass
        _undo(vdir, tmp, st.st_dev, st.st_ino, False)
        return False


def _record_is(vdir: VerifiedDir, name: str, expect: Mapping[str, Any] | None) -> bool:
    """The record ``name`` is exactly ``expect`` (``None``: absent)."""
    now = read_record(vdir, name)
    if now.state is Probe.ABSENT:
        return expect is None
    if now.state is not Probe.PRESENT:
        return False
    if expect is None:
        return False
    try:  # as JSON: 1 is not true
        return json.dumps(now.value, sort_keys=True) == json.dumps(
            dict(expect), sort_keys=True
        )
    except (TypeError, ValueError):
        return False


# ------------------------------------------- 5. executables and environment

#: Where the worker looks for its tools at start (in order).
TRUSTED_DIRS: tuple[str, ...] = (
    "/usr/bin",
    "/bin",
    "/usr/local/bin",
    "/opt/homebrew/bin",
    "/usr/sbin",
)


class Unpinned(Exception):
    """A tool could not be pinned to a trusted file."""


@dataclass(frozen=True)
class Pins:
    """Executables resolved once at worker start: name → absolute path of
    the checked file, and the directories they came from (a child's
    ``PATH``)."""

    exes: Mapping[str, str]
    dirs: tuple[str, ...] = field(default=())

    def __getitem__(self, name: str) -> str:
        return self.exes[name]

    @property
    def search_path(self) -> str:
        return os.pathsep.join(self.dirs)


def _trusted_file(
    path: str, owners: frozenset[int], candidate_uid: int | None, want_dir: bool
) -> str:
    try:
        st = os.stat(path)
    except OSError as exc:
        return f"{path}: {exc.strerror or exc}"
    kind_ok = stat.S_ISDIR(st.st_mode) if want_dir else stat.S_ISREG(st.st_mode)
    if not kind_ok:
        return f"{path}: wrong file type"
    if st.st_uid not in owners:
        return f"{path}: owned by uid {st.st_uid}"
    if candidate_uid is not None and st.st_uid == candidate_uid:
        return f"{path}: owned by the candidate's account"
    if st.st_mode & 0o022:
        return f"{path}: group/other-writable"
    if not want_dir and not st.st_mode & 0o111:
        return f"{path}: not executable"
    return ""


def _trusted_chain(real: str, owners: frozenset[int], candidate_uid: int | None) -> str:
    """Why a resolved directory, or ANY directory above it up to ``/``,
    could let someone outside ``owners`` swap what it names, else ``""``:
    each must be owned by ``owners`` or root, never by the candidate, and
    writable by group/others only when root-owned and sticky (``/tmp``)
    with the next component trusted by the same rule."""
    here = "/"
    for part in ["", *[p for p in real.split("/") if p]]:
        here = os.path.join(here, part) if part else "/"
        try:
            st = _lstat(here)
        except OSError as exc:
            return f"{here}: {exc.strerror or exc}"
        if not stat.S_ISDIR(st.st_mode):
            return f"{here}: not a directory"
        if st.st_uid not in owners and st.st_uid != 0:
            return f"{here}: owned by uid {st.st_uid}"
        if candidate_uid is not None and st.st_uid == candidate_uid:
            return f"{here}: owned by the candidate's account"
        if st.st_mode & 0o022 and not (st.st_uid == 0 and st.st_mode & stat.S_ISVTX):
            return f"{here}: group/other-writable"
    if st.st_mode & 0o022:
        return f"{here}: the directory itself is group/other-writable"
    return ""


def pin_executables(
    names: Iterable[str],
    dirs: Sequence[str] = TRUSTED_DIRS,
    *,
    owners: Iterable[int] | None = None,
    candidate_uid: int | None = None,
) -> Pins:
    """Resolve each tool ONCE: the first ``dirs`` entry (absolute, a
    directory owned by ``owners`` — default root and this service account
    — and not group/other-writable) holding it, the file's real path
    checked the same way and executable. ``candidate_uid`` (the account
    candidate code runs as) may own neither. Raises :class:`Unpinned`. Never
    consults ``PATH``."""
    allowed = frozenset(owners) if owners is not None else frozenset({0, os.getuid()})
    if candidate_uid is not None and candidate_uid in allowed:
        raise Unpinned("the candidate's account cannot also be a trusted owner")
    exes: dict[str, str] = {}
    used: list[str] = []
    for name in names:
        _check_name(name)
        why = [f"{name}: not in {list(dirs)}"]
        for d in dirs:
            if not os.path.isabs(d) or os.path.normpath(d) != d:
                why.append(f"{d}: not an absolute canonical directory")
                continue
            cand = os.path.join(d, name)
            if not os.path.lexists(cand):
                continue
            real = os.path.realpath(cand)
            real_dir = os.path.realpath(d)
            bad = (
                _trusted_chain(real_dir, allowed, candidate_uid)
                or _trusted_chain(os.path.dirname(real), allowed, candidate_uid)
                or _trusted_file(real, allowed, candidate_uid, False)
            )
            if bad:
                why.append(bad)
                continue
            exes[name] = real
            # the child's PATH names the resolved, chain-checked directory
            if real_dir not in used:
                used.append(real_dir)
            break
        else:
            raise Unpinned("; ".join(why))
    return Pins(exes, tuple(used))


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def child_env(
    pins: Pins,
    allow: Iterable[str] = (),
    *,
    set_: Mapping[str, str] | None = None,
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """THE builder of a land child's environment: ``PATH`` is the pinned
    directories; every other name comes from ``base`` (default
    ``os.environ``) only when named in ``allow``, or from ``set_`` (values
    the lander chose). Nothing is inherited by prefix: ``CC``, ``CXX``,
    ``LD_*``, ``DYLD_*``, ``PYTHON*``, ``GIT_*``, ``DOCKER_CONTEXT`` … are
    absent unless named. Names are EXACT strings in any case (fleet-wave
    keeps the lowercase ``http_proxy``/``https_proxy``/``no_proxy``):
    ``http_proxy`` named passes ``http_proxy`` only, never ``HTTP_PROXY``.
    ``PATH`` (in any case) cannot be allow-listed or set."""
    src = os.environ if base is None else base
    env: dict[str, str] = {}
    for name in allow:
        if not _ENV_NAME.fullmatch(name) or name.upper() == "PATH":
            raise ValueError(f"not an allow-listable name: {name!r}")
        value = src.get(name)
        if value is not None:
            env[name] = value
    for name, value in (set_ or {}).items():
        if not _ENV_NAME.fullmatch(name) or name.upper() == "PATH":
            raise ValueError(f"not a settable name: {name!r}")
        env[name] = value
    env["PATH"] = pins.search_path
    return env


# ------------------------------------------------------------ git port


@dataclass(frozen=True)
class GitResult:
    """``rc`` is ``None`` when git did not run or did not finish in time."""

    rc: int | None
    out: str = ""
    err: str = ""


class GitPort(Protocol):
    """The one seam to git (tests fake it)."""

    def run(self, git_dir: str, args: Sequence[str], timeout: float) -> GitResult: ...


class PinnedGit:
    """Runs the PINNED git (``executable=``) under a given environment
    (build it with :func:`child_env`, then
    :func:`precis.workers.land_git.harden_env`), cwd ``/``, no stdin."""

    def __init__(self, exe: str, env: Mapping[str, str]) -> None:
        if not os.path.isabs(exe):
            raise ValueError("a pinned git is an absolute path")
        self.exe = exe
        self.env = dict(env)

    @classmethod
    def worker(cls, env: Mapping[str, str]) -> PinnedGit:
        """The git :func:`worker_pins` resolved for this process."""
        return cls(worker_pins(("git",))["git"], env)

    def with_env(self, extra: Mapping[str, str]) -> PinnedGit:
        """The same pinned git with ``extra`` on top of its env — how a
        caller builds the credential-bearing port for
        :func:`fetch_via_ops` (the credential is the caller's parameter)."""
        return PinnedGit(self.exe, {**self.env, **extra})

    def run(self, git_dir: str, args: Sequence[str], timeout: float) -> GitResult:
        try:
            proc = subprocess.run(
                ["git", f"--git-dir={git_dir}", *args],
                executable=self.exe,
                env=self.env,
                cwd="/",
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            return GitResult(None)
        return GitResult(proc.returncode, proc.stdout, proc.stderr or "")


_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_REF_RE = re.compile(r"refs/[A-Za-z0-9._/-]+")
GIT_SECONDS = 30.0


def _check_ref(ref: str) -> None:
    if (
        not _REF_RE.fullmatch(ref)
        or ".." in ref
        or "//" in ref
        or ref.endswith(("/", ".", ".lock"))
        or "/." in ref
    ):
        raise ValueError(f"not a full, plain ref name: {ref!r}")


def _check_sha(sha: str) -> None:
    if not _SHA_RE.fullmatch(sha):
        raise ValueError(f"not a full object id: {sha!r}")


def ref_state(git: GitPort, git_dir: str, ref: str) -> Found[str]:
    """The sha ``ref`` points at, exactly that ref (``for-each-ref``
    matches by prefix; the exact name is picked out). A failed or
    timed-out git is ``UNKNOWN``; so is any warning on stderr — git skips a
    broken ref with a warning and still exits 0, which must not read as
    ``ABSENT``."""
    _check_ref(ref)
    res = git.run(
        git_dir,
        ["for-each-ref", "--format=%(refname) %(objectname)", ref],
        GIT_SECONDS,
    )
    if res.rc != 0:
        return Found.unknown(f"for-each-ref {ref}: rc {res.rc}")
    if res.err.strip():
        return Found.unknown(f"for-each-ref {ref}: {res.err.strip()[:200]}")
    for line in res.out.splitlines():
        name, _, sha = line.partition(" ")
        if name == ref:
            if not _SHA_RE.fullmatch(sha):
                return Found.unknown(f"{ref}: unreadable object id")
            return Found.present(sha)
    return Found.absent()


def create_ref(
    journal: Journal, git: GitPort, git_dir: str, ref: str, sha: str
) -> OwnedRef | None:
    """Create ``ref`` at ``sha`` ONLY if it does not exist (``update-ref``
    with the all-zero old value: git checks and writes under the ref lock)
    and journal it. ``None`` — nothing journalled — when the ref exists
    (whoever made it, whenever), git fails, or the journal is not written
    (the ref this call created is deleted again at its sha)."""
    _check_ref(ref)
    _check_sha(sha)
    zero = "0" * len(sha)
    if sha == zero:
        raise ValueError("the all-zero object id deletes; it is never created")
    res = git.run(
        git_dir,
        ["update-ref", "--no-deref", "-m", "land: create-only", ref, sha, zero],
        GIT_SECONDS,
    )
    if res.rc != 0:
        return None
    owned = OwnedRef(git_dir, ref, sha)
    if not journal._record(owned):
        git.run(git_dir, ["update-ref", "--no-deref", "-d", ref, sha], GIT_SECONDS)
        return None
    return owned


def delete_git_ref(journal: Journal, git: GitPort, owned: OwnedRef) -> Removal:
    """Delete a journalled ref only while it still points at the recorded
    sha (``update-ref -d <ref> <sha>``: git re-checks it atomically). The
    removal authority is consumed before the delete, so a retry after a
    later job re-created the same ref at the same sha is ``REFUSED``."""
    if journal.holds(owned) is not Probe.PRESENT:
        return Removal.REFUSED
    now = ref_state(git, owned.git_dir, owned.ref)
    if now.state is Probe.ABSENT:
        return Removal.GONE if journal._take(owned) else Removal.REFUSED
    if now.state is not Probe.PRESENT or now.value != owned.sha:
        return Removal.REFUSED
    if not journal._take(owned):
        return Removal.REFUSED
    res = git.run(
        owned.git_dir,
        ["update-ref", "--no-deref", "-d", owned.ref, owned.sha],
        GIT_SECONDS,
    )
    return Removal.REMOVED if res.rc == 0 else Removal.REFUSED


def fetch_commit(
    git: GitPort, git_dir: str, remote: str, src: str, *, expect: str | None = None
) -> Found[str]:
    """Fetch ``src`` from ``remote`` writing NO ref (``--refmap=`` turns
    off the remote-tracking update; no destination, so only
    ``FETCH_HEAD``) and answer the commit that fetch brought —
    ``FETCH_HEAD^{commit}`` right after it, compared with ``expect`` when
    given. Create the destination with :func:`create_ref` at that sha.
    Use a git dir no other job fetches into."""
    if not remote or remote.startswith("-") or not src or src.startswith(("-", "+")):
        raise ValueError("remote and source must be plain names")
    if ":" in src:
        raise ValueError("a source refspec has no destination here")
    if expect is not None:
        _check_sha(expect)
    res = git.run(
        git_dir,
        ["fetch", "--no-tags", "--no-recurse-submodules", "--refmap=", remote, src],
        GIT_SECONDS * 4,
    )
    if res.rc != 0:
        return Found.unknown(f"fetch {src}: rc {res.rc}")
    head = git.run(
        git_dir, ["rev-parse", "--verify", "FETCH_HEAD^{commit}"], GIT_SECONDS
    )
    sha = head.out.strip()
    if head.rc != 0 or not _SHA_RE.fullmatch(sha):
        return Found.unknown("FETCH_HEAD unreadable after the fetch")
    if expect is not None and sha != expect:
        return Found.unknown(f"fetched {sha[:12]}, expected {expect[:12]}")
    return Found.present(sha)


# ---------------------------------------------------------- docker port

#: Docker object kinds this primitive knows, with ``ls`` addressing by id.
DOCKER_KINDS = frozenset({"container", "network", "volume"})
_DOCKER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
_PROJECT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
DOCKER_SECONDS = 20.0


class DockerPort(Protocol):
    """The one seam to docker (tests fake it). ``endpoint`` is the daemon
    the port talks to; ``ls`` answers the FULL ids/names of ``kind``
    objects matching every ``key=value`` filter, ``None`` on any failure;
    ``rm`` removes one by full id/name."""

    endpoint: str

    def ls(self, kind: str, filters: Sequence[str]) -> list[str] | None: ...

    def rm(self, kind: str, ident: str) -> bool: ...


class PinnedDocker:
    """Runs the PINNED docker (``executable=``; argv stays a literal
    ``["docker", <verb>, …]``) under ``env``, which must name the daemon
    (``DOCKER_HOST == endpoint``) and carry no ``DOCKER_CONTEXT`` — else
    every call fails, which the probes read as ``UNKNOWN``."""

    def __init__(self, exe: str, env: Mapping[str, str], endpoint: str) -> None:
        if not os.path.isabs(exe):
            raise ValueError("a pinned docker is an absolute path")
        self.exe = exe
        self.env = dict(env)
        self.endpoint = endpoint

    @classmethod
    def worker(cls, env: Mapping[str, str], endpoint: str) -> PinnedDocker:
        """The docker :func:`worker_pins` resolved for this process."""
        return cls(worker_pins(frozenset({"docker"}))["docker"], env, endpoint)

    def _env_ok(self) -> bool:
        return (
            bool(self.endpoint)
            and self.env.get("DOCKER_HOST") == self.endpoint
            and "DOCKER_CONTEXT" not in self.env
        )

    def _opts(self) -> dict[str, Any]:
        return {
            "executable": self.exe,
            "env": self.env,
            "cwd": "/",
            "stdin": subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }

    def ls(self, kind: str, filters: Sequence[str]) -> list[str] | None:
        # Each argv is a literal ``["docker", <probe verb>, …]`` (the
        # launch-admission ratchet's container-probe rule).
        if not self._env_ok():
            return None
        flt = [a for f in filters for a in ("--filter", f)]
        try:
            if kind == "container":
                proc = subprocess.run(
                    ["docker", "ps", "-a", "-q", "--no-trunc", *flt],
                    timeout=DOCKER_SECONDS,
                    **self._opts(),
                )
            elif kind == "network":
                proc = subprocess.run(
                    ["docker", "network", "ls", "-q", "--no-trunc", *flt],
                    timeout=DOCKER_SECONDS,
                    **self._opts(),
                )
            elif kind == "volume":
                proc = subprocess.run(
                    ["docker", "volume", "ls", "-q", *flt],
                    timeout=DOCKER_SECONDS,
                    **self._opts(),
                )
            else:
                return None
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    def rm(self, kind: str, ident: str) -> bool:
        if not self._env_ok():
            return False
        try:
            if kind == "container":
                proc = subprocess.run(
                    ["docker", "rm", "-f", "--", ident],
                    timeout=DOCKER_SECONDS,
                    **self._opts(),
                )
            elif kind == "network":
                proc = subprocess.run(
                    ["docker", "network", "rm", "--", ident],
                    timeout=DOCKER_SECONDS,
                    **self._opts(),
                )
            elif kind == "volume":
                proc = subprocess.run(
                    ["docker", "volume", "rm", "--", ident],
                    timeout=DOCKER_SECONDS,
                    **self._opts(),
                )
            else:
                return False
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0


def _check_docker(kind: str, ident: str) -> None:
    if kind not in DOCKER_KINDS:
        raise ValueError(f"unknown docker kind {kind!r}")
    if not _DOCKER_ID.fullmatch(ident):
        raise ValueError(f"not a docker id/name: {ident!r}")


def _listed(
    docker: DockerPort, kind: str, ident: str, label: str, endpoint: str
) -> Probe:
    """``kind`` ``ident`` on ``endpoint``'s daemon carrying ``label``
    (``key=value``), by an exact id match in a filtered listing — no
    inspect. Another daemon, or a failed listing, is ``UNKNOWN``."""
    _check_docker(kind, ident)
    if docker.endpoint != endpoint:
        return Probe.UNKNOWN
    key = "name" if kind == "volume" else "id"
    got = docker.ls(kind, [f"{key}={ident}", f"label={label}"])
    if got is None:
        return Probe.UNKNOWN
    return Probe.PRESENT if ident in got else Probe.ABSENT


def _nonce_label(attempt: Attempt) -> str:
    return f"{NONCE_LABEL}={attempt.nonce}"


def docker_has(
    docker: DockerPort, kind: str, ident: str, attempt: Attempt, *, endpoint: str
) -> Probe:
    """Whether ``kind`` ``ident`` exists on ``endpoint``'s daemon WITH this
    attempt's nonce label (see :func:`_listed`)."""
    return _listed(docker, kind, ident, _nonce_label(attempt), endpoint)


def claim_docker(
    journal: Journal, docker: DockerPort, kind: str, created_id: str
) -> OwnedDocker | None:
    """Journal the object a create just RETURNED — only once it lists back
    with this attempt's nonce label on this port's daemon. A create that
    failed on "exists" returned no id and has nothing to claim.

    The listing that proves the label runs INSIDE the journal's locked step
    that records it (:meth:`Journal._record` ``prove=``), so a claim can
    never be recorded across another call's consume; an object this
    attempt already consumed is never claimed again. A claim that cannot
    get the lock in time refuses."""
    _check_docker(kind, created_id)
    label = _nonce_label(journal.attempt)
    owned = OwnedDocker(docker.endpoint, kind, created_id, label)

    def prove() -> bool:
        return (
            _listed(docker, kind, created_id, label, docker.endpoint) is Probe.PRESENT
        )

    return owned if journal._record(owned, prove=prove) else None


def remove_docker(journal: Journal, docker: DockerPort, owned: OwnedDocker) -> Removal:
    """Remove a journalled docker object by its RECORDED id, only on the
    recorded daemon and only while it still carries the recorded label;
    the removal authority is consumed first (a retry is ``REFUSED``). A
    container goes alone: its volumes are removed only through their own
    journal entries."""
    if journal.holds(owned) is not Probe.PRESENT:
        return Removal.REFUSED
    now = _listed(docker, owned.kind, owned.ident, owned.label, owned.endpoint)
    if now is Probe.ABSENT:
        # Not there with our label: gone, or there with another label (a
        # different object now answers to that id) — never ours to touch.
        key = "name" if owned.kind == "volume" else "id"
        bare = docker.ls(owned.kind, [f"{key}={owned.ident}"])
        if bare is not None and owned.ident not in bare and journal._take(owned):
            return Removal.GONE
        return Removal.REFUSED
    if now is not Probe.PRESENT or not journal._take(owned):
        return Removal.REFUSED
    # the label is re-checked by the recorded id right before the rm,
    # after the consume (adjacent to the act)
    again = _listed(docker, owned.kind, owned.ident, owned.label, owned.endpoint)
    if again is not Probe.PRESENT:
        return Removal.REFUSED
    return Removal.REMOVED if docker.rm(owned.kind, owned.ident) else Removal.REFUSED


def compose_project(docker: DockerPort, project: str, *, endpoint: str) -> Probe:
    """Whether anything — container, network or volume — of compose project
    ``project`` exists on ``endpoint``'s daemon: ``ABSENT`` only when all
    three listings answered and were empty."""
    if not _PROJECT_RE.fullmatch(project):
        raise ValueError(f"not a compose project name: {project!r}")
    if docker.endpoint != endpoint:
        return Probe.UNKNOWN
    states = []
    for kind in _DOCKER_ORDER:
        got = docker.ls(kind, [f"label={COMPOSE_PROJECT_LABEL}={project}"])
        states.append(
            Probe.UNKNOWN if got is None else Probe.PRESENT if got else Probe.ABSENT
        )
    if Probe.PRESENT in states:
        return Probe.PRESENT
    if Probe.UNKNOWN in states:
        return Probe.UNKNOWN
    return Probe.ABSENT


#: Removal order: containers hold networks and volumes.
_DOCKER_ORDER = ("container", "network", "volume")


def _nonce_project(journal: Journal, project: str) -> bool:
    return bool(_PROJECT_RE.fullmatch(project)) and journal.attempt.nonce in project


def compose_vacant(journal: Journal, docker: DockerPort, project: str) -> bool:
    """BEFORE ``compose up``: ``True`` only when ``project`` carries this
    attempt's nonce (it derives from the lander-created tree dir's name)
    and nothing of it exists on the port's daemon — an occupied or
    unknown project, or a name without the nonce, refuses. The vacancy is
    journalled for THIS attempt and daemon: it is what
    :func:`claim_compose` later consumes."""
    if not _nonce_project(journal, project):
        return False
    if compose_project(docker, project, endpoint=docker.endpoint) is not Probe.ABSENT:
        return False
    return journal._vacant(project, docker.endpoint)


def claim_compose(
    journal: Journal, docker: DockerPort, project: str
) -> Found[list[OwnedDocker]]:
    """AFTER ``compose up``: journal every container, network and volume
    listed under the project label, by id, with that label to re-check —
    ONLY when this attempt journalled the project vacant on this very
    daemon (:func:`compose_vacant`) and has not claimed since. The vacancy
    is consumed first, so a retried or overlapping claim gets nothing. What
    is listed then was created after a proven-empty point under a name only
    this attempt's nonce makes, i.e. by this launch. ``UNKNOWN`` for a name
    without the nonce, no unconsumed vacancy, a failed listing or journal
    write — what was journalled before that stays journalled."""
    if not _nonce_project(journal, project):
        return Found.unknown(f"{project!r} does not carry this attempt's nonce")
    # check-and-consume in ONE locked journal step: of two overlapping
    # claims exactly one gets the vacancy
    if not journal._claim_vacancy(project, docker.endpoint):
        return Found.unknown(
            f"{project}: no unconsumed vacancy on this daemon (or no journal lock)"
        )
    label = f"{COMPOSE_PROJECT_LABEL}={project}"
    out: list[OwnedDocker] = []
    for kind in _DOCKER_ORDER:
        got = docker.ls(kind, [f"label={label}"])
        if got is None:
            return Found.unknown(f"{project}: {kind} listing failed")
        for ident in got:
            if not _DOCKER_ID.fullmatch(ident):
                return Found.unknown(f"{project}: unreadable {kind} id")
            owned = OwnedDocker(docker.endpoint, kind, ident, label)
            if not journal._record(owned):
                return Found.unknown(f"{project}: journal not written")
            out.append(owned)
    return Found.present(out)


def release_docker(
    journal: Journal, docker: DockerPort
) -> Found[list[tuple[OwnedDocker, Removal]]]:
    """Remove every docker object this attempt journalled, containers
    first, each by :func:`remove_docker`. ``UNKNOWN`` — nothing removed,
    retry later — for an unreadable journal; ``PRESENT([])`` when there is
    nothing (no journal, or no docker entries)."""
    got = journal.entries()
    if got.state is Probe.ABSENT:
        return Found.present([])
    if got.state is not Probe.PRESENT:
        return Found.unknown(got.why or "journal unreadable")
    mine = [e for e in got.value or [] if isinstance(e, OwnedDocker)]
    mine.sort(key=lambda e: _DOCKER_ORDER.index(e.kind))
    return Found.present([(e, remove_docker(journal, docker, e)) for e in mine])


# ------------------------------------------------------------- worktrees


def _gitfile_target(text: str) -> str | None:
    line = text.strip()
    if "\n" in line or not line.startswith("gitdir: "):
        return None
    return line[len("gitdir: ") :]


def claim_worktree(
    journal: Journal, vdir: VerifiedDir, tree: OwnedPath, admin: VerifiedDir
) -> OwnedWorktree | None:
    """After ``git worktree add`` INTO ``tree`` (a directory this attempt
    created with :func:`make_dir`): journal the worktree with git's admin
    entry for it, ``admin`` being the verified ``<common git dir>/worktrees``.
    Only when the tree's ``.git`` file names ``<admin>/<entry>`` and that
    entry's ``gitdir`` names the tree's ``.git`` back.

    An UPGRADE of authority: the worktree entry retires the tree's ``path``
    entry in the same journal line (one live authority: after this,
    :func:`remove_path` on ``tree`` is ``REFUSED``). Idempotent: claiming
    again returns the same worktree and records nothing."""
    if not tree.is_dir:
        return None
    if (vdir.path, vdir.dev, vdir.ino) != (tree.dir, tree.dir_dev, tree.dir_ino):
        return None
    opened = vdir.open_dir(tree.name)
    if opened.state is not Probe.PRESENT or opened.value is None:
        return None
    with opened.value as td:
        if (td.dev, td.ino) != (tree.dev, tree.ino):
            return None
        dotgit = td.read_regular(".git", max_bytes=4096)
    if dotgit.state is not Probe.PRESENT or dotgit.value is None:
        return None
    target = _gitfile_target(dotgit.value.decode("utf-8", "replace"))
    if target is None or os.path.dirname(target) != admin.path:
        return None
    entry = os.path.basename(target)
    try:
        _check_name(entry)
    except ValueError:
        return None
    back = admin.open_dir(entry)
    if back.state is not Probe.PRESENT or back.value is None:
        return None
    with back.value as ed:
        gitdir = ed.read_regular("gitdir", max_bytes=4096)
        edev, eino = ed.dev, ed.ino
    if gitdir.state is not Probe.PRESENT or gitdir.value is None:
        return None
    if (
        gitdir.value.decode("utf-8", "replace").strip()
        != f"{tree.dir}/{tree.name}/.git"
    ):
        return None
    owned = OwnedWorktree(
        tree.dir,
        tree.dir_dev,
        tree.dir_ino,
        tree.name,
        tree.dev,
        tree.ino,
        admin.path,
        admin.dev,
        admin.ino,
        entry,
        edev,
        eino,
    )
    return owned if journal._record(owned, retires=tree) else None


def _dir_is(vdir: VerifiedDir, name: str, dev: int, ino: int) -> Probe:
    """``PRESENT``: ``name`` is that very directory; ``ABSENT``: nothing
    there; ``UNKNOWN``: something else (or unreadable)."""
    seen = vdir.stat_entry(name)
    if seen.state is not Probe.PRESENT or seen.value is None:
        return seen.state
    st = seen.value
    if (st.st_dev, st.st_ino) != (dev, ino) or not stat.S_ISDIR(st.st_mode):
        return Probe.UNKNOWN
    return Probe.PRESENT


def _drop_dir(vdir: VerifiedDir, name: str, dev: int, ino: int) -> Removal:
    now = _dir_is(vdir, name, dev, ino)
    if now is Probe.ABSENT:
        return Removal.GONE
    if (
        now is not Probe.PRESENT
        or not shutil.rmtree.avoids_symlink_attacks
        or _holds_persistent(vdir, name) is not Probe.ABSENT
    ):
        return Removal.REFUSED
    try:
        shutil.rmtree(name, dir_fd=vdir.fd)
    except OSError:
        return Removal.REFUSED
    return Removal.REMOVED


def remove_worktree(
    journal: Journal, vdir: VerifiedDir, admin: VerifiedDir, owned: OwnedWorktree
) -> Removal:
    """Remove a journalled worktree AND git's admin entry for THAT worktree
    only (no repo-wide ``worktree prune``): each by its recorded inode,
    fd-relative, never following a link. The tree goes first; if it is not
    provably ours the admin entry is left too."""
    if journal.holds(owned) is not Probe.PRESENT:
        return Removal.REFUSED
    if (vdir.path, vdir.dev, vdir.ino) != (
        owned.tree_dir,
        owned.tree_dir_dev,
        owned.tree_dir_ino,
    ) or (admin.path, admin.dev, admin.ino) != (
        owned.admin_dir,
        owned.admin_dev,
        owned.admin_ino,
    ):
        return Removal.REFUSED
    # Both identities are checked BEFORE the authority is consumed; then
    # it is consumed (a retry is REFUSED), then each goes.
    tree_now = _dir_is(vdir, owned.tree_name, owned.tree_dev, owned.tree_ino)
    entry_now = _dir_is(admin, owned.entry, owned.entry_dev, owned.entry_ino)
    if Probe.UNKNOWN in (tree_now, entry_now):
        return Removal.REFUSED
    # a tree (or admin entry) holding a persistent directory is never ours
    # to remove recursively
    for d, name, now in (
        (vdir, owned.tree_name, tree_now),
        (admin, owned.entry, entry_now),
    ):
        if now is Probe.PRESENT and _holds_persistent(d, name) is not Probe.ABSENT:
            return Removal.REFUSED
    if not journal._take(owned):
        return Removal.REFUSED
    tree = _drop_dir(vdir, owned.tree_name, owned.tree_dev, owned.tree_ino)
    if tree is Removal.REFUSED:
        return Removal.REFUSED
    entry = _drop_dir(admin, owned.entry, owned.entry_dev, owned.entry_ino)
    if entry is Removal.REFUSED:
        return Removal.REFUSED
    if Removal.REMOVED in (tree, entry):
        return Removal.REMOVED
    return Removal.GONE


# -------------------------------------------------- the attempt in job meta

#: The job-meta key every slice persists the attempt under.
ATTEMPT_META_KEY = "land_attempt"


class MetaPort(Protocol):
    """The job's record as this module reads and writes it — what
    :class:`precis.workers.executors._context.DispatchContext` provides.
    ``ref_id`` is the job; ``meta`` the claim-time snapshot (read for the
    job's identity, ``meta.params.todo_id``, only). Every transition of a
    key this module owns is ONE :meth:`cas_meta`: that key alone becomes
    ``new`` only while its stored value equals ``expected`` (``None`` =
    absent), else nothing changes and the caller re-reads
    (:meth:`meta_now`) and applies the adopt rule to what is there. No
    read-modify-write of the meta map, no unconditional ``set_meta`` of an
    owned key, no process-local cache standing in for the record."""

    @property
    def ref_id(self) -> int: ...

    @property
    def meta(self) -> Mapping[str, Any]: ...

    def cas_meta(self, key: str, expected: Any, new: Any) -> bool: ...

    def meta_now(self) -> Mapping[str, Any] | None: ...


def _now(ctx: MetaPort) -> Found[Mapping[str, Any]]:
    """The job's committed meta, re-read (never the claim-time snapshot)."""
    got = ctx.meta_now()
    if got is None:
        return Found.unknown("the job's record is gone")
    return Found.present(got)


def _record_of(attempt: Attempt) -> dict[str, Any]:
    return {
        "todo_id": attempt.todo_id,
        "job_id": attempt.job_id,
        "nonce": attempt.nonce,
    }


def _stored_attempt(
    ctx: MetaPort, todo_id: int, job_id: int
) -> tuple[Found[Attempt], Any]:
    """The persisted Attempt as committed now, and its raw stored value
    (the ``expected`` of a later compare-and-set): ``ABSENT`` none,
    ``UNKNOWN`` malformed or another todo's/job's (ids must be ``int``,
    never ``bool``)."""
    now = _now(ctx)
    if now.state is not Probe.PRESENT or now.value is None:
        return Found.unknown(now.why), None
    if ATTEMPT_META_KEY not in now.value:
        return Found.absent(), None
    raw = now.value[ATTEMPT_META_KEY]
    if not isinstance(raw, dict):
        return Found.unknown("the persisted attempt is not an object"), raw
    t, j, n = raw.get("todo_id"), raw.get("job_id"), raw.get("nonce")
    if type(t) is not int or type(j) is not int or not isinstance(n, str):
        return Found.unknown("the persisted attempt is malformed"), raw
    if (t, j) != (todo_id, job_id):
        return Found.unknown(f"the persisted attempt is td{t}-j{j}'s"), raw
    try:
        return Found.present(Attempt(t, j, n)), raw
    except ValueError as exc:
        return Found.unknown(f"the persisted attempt is malformed ({exc})"), raw


def _persist(ctx: MetaPort, attempt: Attempt) -> Found[Attempt]:
    """Persist ``attempt`` where the job has none: ONE compare-and-set from
    absent. Lost to a concurrent writer → the record is re-read and the
    WINNER is the answer (REUSE: every caller of one job ends with the
    same attempt); anything unreadable there is ``UNKNOWN``."""
    if ctx.cas_meta(ATTEMPT_META_KEY, None, _record_of(attempt)):
        return Found.present(attempt)
    stored, _raw = _stored_attempt(ctx, attempt.todo_id, attempt.job_id)
    if stored.state is Probe.ABSENT:
        return Found.unknown("the attempt was neither written nor found")
    return stored


def job_attempt(
    ctx: MetaPort, todo_id: int, job_id: int, *, start: bool = False
) -> Found[Attempt]:
    """THE accessor for the attempt in job meta, read from the committed
    record (``ctx.meta_now``). The persisted attempt when there is one —
    ``start`` or not: a retried launch REUSES it, never replaces it (a NEW
    attempt for a job that has one is :func:`restart_attempt`, which needs
    the old one's journal closed). With none: ``ABSENT``, or with
    ``start=True`` a fresh one, persisted by ONE compare-and-set from
    absent before it is returned — of two concurrent starts both return
    the winner. ``UNKNOWN`` when the record is malformed or another
    todo's/job's (never replaced).

    ``todo_id``/``job_id`` must be the context's own (``ctx.ref_id`` and
    ``meta.params.todo_id``), else ``UNKNOWN``."""
    why = _job_identity(ctx, todo_id, job_id)
    if why:
        return Found.unknown(why)
    stored, _raw = _stored_attempt(ctx, todo_id, job_id)
    if stored.state is not Probe.ABSENT or not start:
        return stored
    return _persist(ctx, Attempt.new(todo_id, job_id))


def restart_attempt(
    ctx: MetaPort, todo_id: int, job_id: int, *, journal_dir: VerifiedDir
) -> Found[Attempt]:
    """Start a NEW attempt for a job that has one — the one explicit way to
    replace a persisted attempt: only when the old attempt's journal in
    ``journal_dir`` is CLOSED (:func:`close_journal`: nothing of it is
    live), then ONE compare-and-set from the old record to the new. A
    concurrent change of the record, an open or unreadable journal, or no
    persisted attempt refuses (``UNKNOWN``; ``ABSENT`` when the job has no
    attempt — use :func:`job_attempt` ``start=True``)."""
    why = _job_identity(ctx, todo_id, job_id)
    if why:
        return Found.unknown(why)
    stored, raw = _stored_attempt(ctx, todo_id, job_id)
    if stored.state is not Probe.PRESENT or stored.value is None:
        return stored
    if Journal(journal_dir, stored.value).closed() is not Probe.PRESENT:
        return Found.unknown("the current attempt's journal is not closed")
    fresh = Attempt.new(todo_id, job_id)
    if not ctx.cas_meta(ATTEMPT_META_KEY, raw, _record_of(fresh)):
        return Found.unknown("the attempt changed concurrently: re-read")
    return Found.present(fresh)


def _job_identity(ctx: Any, todo_id: int, job_id: int) -> str:
    """Why ``todo_id``/``job_id`` are not ``ctx``'s own job, else ``""``:
    the job is ``ctx.ref_id``, the todo ``meta.params.todo_id`` — the two
    places the lander itself reads them from (``land_slice._journal_of``)."""
    if type(todo_id) is not int or type(job_id) is not int:
        return "todo and job ids are ints"
    ref = getattr(ctx, "ref_id", None)
    if type(ref) is not int or ref != job_id:
        return f"job {job_id} is not the context's job ({ref!r})"
    params = (getattr(ctx, "meta", None) or {}).get("params") or {}
    raw = params.get("todo_id") if isinstance(params, dict) else None
    try:
        todo = (
            int(raw)
            if isinstance(raw, (int, str))
            and not isinstance(raw, bool)
            and str(raw).isdigit()
            else None
        )
    except ValueError:
        todo = None
    if todo != todo_id:
        return f"todo {todo_id} is not the context's todo ({raw!r})"
    return ""


#: The executor's submit intent (``ssh_node`` mints it; ``run_slice``'s
#: ``_launch_attempt_dir`` makes the run dir by it) — the ONE place an
#: adopted nonce may come from.
SUBMIT_ATTEMPT_KEY = "submit_attempt"


def adopt_attempt(
    ctx: MetaPort,
    todo_id: int,
    job_id: int,
    *,
    root: str,
    journal_dir: VerifiedDir,
    uid: int | None = None,
) -> Found[Attempt]:
    """Make THIS job's own submit intent (``meta.submit_attempt``) its
    Attempt — never a nonce a caller names (it takes the job, not a
    string). Refuses (``UNKNOWN``), changing nothing, unless:

    1. the intent is exactly 32 lowercase hex, written on this host
       (``submit_host``) with ``submit_started_at`` set;
    2. ``<root>/td<todo>/<nonce>`` exists under the VERIFIED ops root as a
       worker-owned run dir (:func:`open_attempt`, the trust rule) — a dir
       of another account, another todo, or none, refuses;
    3. a persisted Attempt, if any, has that very nonce (never overwritten;
       an equal one is a restore);
    4. nothing is journalled retroactively: EVERY adoption — an equal
       persisted attempt included — ensures the adoption point in
       ``journal_dir``'s journal (:meth:`Journal._begin`, under the journal
       lock, appended only if that journal has none for the nonce) BEFORE
       the attempt is persisted (one compare-and-set from absent; a
       concurrent adopter of the same intent is the same answer).
    ``ABSENT`` when the job has no submit intent at all."""
    intent = _submit_intent(ctx, todo_id, job_id)
    if intent.state is not Probe.PRESENT or intent.value is None:
        return Found(intent.state, None, intent.why)
    attempt, persisted = intent.value
    run = open_attempt(root, f"td{todo_id}", attempt, uid=uid)
    if run.state is not Probe.PRESENT or run.value is None:
        return Found.unknown(
            f"no trusted run dir for the submit intent: {run.why or 'absent'}"
        )
    run.value.close()
    return _adopt(ctx, attempt, persisted, journal_dir)


def _submit_intent(
    ctx: MetaPort, todo_id: int, job_id: int
) -> Found[tuple[Attempt, bool]]:
    """THE accessor for the executor's submit intent — the one place an
    adopted or submit-time nonce comes from: this job's own
    ``meta.submit_attempt``, exactly 32 lowercase hex, this host's
    (``submit_host``) and started (``submit_started_at``), and equal to the
    persisted Attempt if there is one (read from the committed record).
    ``(attempt, already persisted)``."""
    from precis.workers import admission

    why = _job_identity(ctx, todo_id, job_id)
    if why:
        return Found.unknown(why)
    now = _now(ctx)
    if now.state is not Probe.PRESENT or now.value is None:
        return Found.unknown(now.why)
    meta = now.value
    nonce = meta.get(SUBMIT_ATTEMPT_KEY)
    if nonce is None:
        return Found.absent()
    if not isinstance(nonce, str) or not _NONCE_RE.fullmatch(nonce):
        return Found.unknown("the submit intent is not 32 lowercase hex")
    if meta.get("submit_host") != admission.local_host() or not meta.get(
        "submit_started_at"
    ):
        return Found.unknown("the submit intent is not this host's")
    try:
        attempt = Attempt(todo_id, job_id, nonce)
    except ValueError as exc:
        return Found.unknown(str(exc))
    stored, _raw = _stored_attempt(ctx, todo_id, job_id)
    if stored.state is Probe.UNKNOWN:
        return Found.unknown(stored.why)
    if stored.state is Probe.PRESENT and stored.value != attempt:
        return Found.unknown("the job already has another persisted attempt")
    return Found.present((attempt, stored.state is Probe.PRESENT))


def _adopt(
    ctx: MetaPort, attempt: Attempt, persisted: bool, journal_dir: VerifiedDir
) -> Found[Attempt]:
    """The adoption point in ``journal_dir``'s journal (ensured EVERY time,
    under its lock), THEN — when not yet persisted — the attempt by one
    compare-and-set from absent; a lost race is fine only to the very same
    attempt (rule 3)."""
    if not Journal(journal_dir, attempt)._begin():
        return Found.unknown("the adoption point could not be journalled")
    if persisted:
        return Found.present(attempt)
    won = _persist(ctx, attempt)
    if won.state is Probe.PRESENT and won.value != attempt:
        return Found.unknown("the job adopted another attempt concurrently")
    return won


def create_attempt_dir(
    ctx: MetaPort,
    todo_id: int,
    job_id: int,
    *,
    root: str,
    journal_dir: VerifiedDir,
    uid: int | None = None,
) -> Found[tuple[Attempt, VerifiedDir]]:
    """A submit-time attempt's run dir (ruling (a)): the nonce is THIS
    job's own ``meta.submit_attempt`` (:func:`_submit_intent`, no nonce
    parameter). In this order: the verified root; the persistent
    ``td<todo>`` (:func:`ensure_dir`); an untrusted entry already at the
    nonce refuses before anything is written; the adoption (:func:`_adopt`:
    the adoption point journalled, the Attempt persisted by compare-and-set
    — concurrent callers all hold the same attempt BEFORE any run dir is
    made); then ``<root>/td<todo>/<nonce>`` created EXCLUSIVELY, mode 0700,
    and journalled. A directory that already EXISTS (``EEXIST``: another
    caller's create, a resume) is never overwritten: it is taken only by
    the adopt rule (a worker-owned run dir by the trust rule); a create of
    ours that failed after the ``mkdir`` takes nothing. Returns the attempt
    and the open handle (the caller closes it)."""
    intent = _submit_intent(ctx, todo_id, job_id)
    if intent.state is not Probe.PRESENT or intent.value is None:
        return Found(intent.state, None, intent.why)
    attempt, persisted = intent.value
    top = VerifiedDir.open_root(root, uid=uid, ops_root=True)
    if top.state is not Probe.PRESENT or top.value is None:
        return Found.unknown(f"ops root not trusted: {top.why or 'absent'}")
    with top.value as base:
        parent = ensure_dir(base, f"td{todo_id}")
    if parent.state is not Probe.PRESENT or parent.value is None:
        return Found.unknown(f"td{todo_id} not trusted: {parent.why or 'absent'}")
    with parent.value as pdir:
        seen = pdir.stat_entry(attempt.nonce)
        if seen.state is Probe.UNKNOWN:
            return Found.unknown(seen.why)
        if seen.state is Probe.PRESENT:
            # opened under the registry lock: never one its creator undoes
            got = _open_published(pdir, attempt.nonce)
            if got.state is Probe.PRESENT and got.value is not None:
                got.value.close()
            elif got.state is not Probe.ABSENT:
                return Found.unknown(
                    f"{attempt.nonce} exists and is not ours: {got.why}"
                )
        adopted = _adopt(ctx, attempt, persisted, journal_dir)
        if adopted.state is not Probe.PRESENT:
            return Found(adopted.state, None, adopted.why)
        return _run_dir(Journal(journal_dir, attempt), pdir, attempt)


def _run_dir(
    journal: Journal, pdir: VerifiedDir, attempt: Attempt
) -> Found[tuple[Attempt, VerifiedDir]]:
    """The attempt's run dir in ``pdir``: made (exclusive, journalled), or —
    ONLY when ``mkdir`` answered ``EEXIST`` — the existing one taken by the
    adopt rule (worker-owned, not group/other-writable, not a link)."""
    made, existed = _attempt_dir(journal, pdir)
    if made.state is Probe.PRESENT and made.value is not None:
        return Found.present((attempt, made.value))
    if not existed:
        return Found.unknown(f"{attempt.nonce}: not created ({made.why})")
    again = _open_published(pdir, attempt.nonce)
    if again.state is Probe.PRESENT and again.value is not None:
        return Found.present((attempt, again.value))
    return Found.unknown(f"{attempt.nonce} is not ours: {again.why or 'absent'}")


def ensure_ops_child(
    root: str, name: str, *, uid: int | None = None
) -> Found[VerifiedDir]:
    """The persistent directory ``name`` directly in the configured ops
    root (``land-envs``, ``land-harness``, ``verify-runs``, ``td<todo>``):
    opens ``root`` (CANONICAL, :func:`canonical_root`) with the root
    authority, :func:`ensure_dir` s the child there, closes the root handle
    itself and returns only the CHILD's handle (the caller closes it). The
    root-authority handle never leaves this module. The third and last
    site that passes ``ops_root=True`` (a test lists them)."""
    _check_free_name(name)
    top = VerifiedDir.open_root(root, uid=uid, ops_root=True)
    if top.state is not Probe.PRESENT or top.value is None:
        return Found.unknown(f"ops root not trusted: {top.why or 'absent'}")
    with top.value as base:
        return ensure_dir(base, name)


def _open_published(parent: VerifiedDir, name: str) -> Found[VerifiedDir]:
    """Take an EXISTING attempt directory ``name`` in ``parent`` (the adopt
    rule: :meth:`VerifiedDir.open_dir`) while holding ``parent``'s registry
    lock — the lock :func:`_mkdir` holds from its ``mkdir`` until the
    journal record succeeded or the directory was undone. So the handle is
    never on a directory its creator is about to remove: a creator that
    undid answers ``ABSENT`` here. No lock in time → ``UNKNOWN``."""
    with _locked(parent, DIRS_REGISTRY, Journal.MAX_BYTES) as reg:
        if reg is None:
            return Found.unknown(f"{parent.path}: directory registry not locked")
        return parent.open_dir(name)


def ensure_dir(parent: VerifiedDir, name: str) -> Found[VerifiedDir]:
    """A PERSISTENT lander directory under ``parent`` (``td<todo>``, the
    land-harness or land-envs root and their slots, ``verify-runs``): made
    0700 through the handle if absent — a lost race to another create is
    fine — then opened by the trust rule (:meth:`VerifiedDir.open_dir`:
    the worker's, not group/other-writable, not a symlink) and marked
    (:data:`PERSISTENT_MARK`). It is NOT journalled and no attempt ever
    removes it (a recursive removal refuses any tree holding the mark).

    Apart from :func:`make_dir`, under ``parent``'s registry lock: an
    existing directory that an attempt made (:data:`DIRS_REGISTRY` lists
    its inode) is ``UNKNOWN``, never taken as persistent; an existing
    unmarked one no attempt made (a directory from before this module) is
    marked and taken. An existing entry that fails the trust rule is
    ``UNKNOWN`` and left as it is.

    PARENT RULE: ``parent`` is the configured ops root (:attr:`VerifiedDir.
    is_root`, set only by ``open_root(..., ops_root=True)``) or carries
    :data:`PERSISTENT_MARK` (the worker's own file, read through
    :meth:`VerifiedDir.read_regular`); any other parent is ``UNKNOWN``. What
    this gives: no caller makes a persistent directory anywhere else.
    What it does NOT give: the mark is a plain file in the directory, so
    candidate content (a tracked ``.precis-persistent`` in a journalled
    worktree) can forge a persistent parent — gripe filed; the fix
    direction is persistence recorded in the PARENT's registry.
    :func:`remove_path`'s marker scan is the second check."""
    _check_free_name(name)
    if not parent.is_root:
        mark = parent.read_regular(PERSISTENT_MARK, max_bytes=64)
        if mark.state is not Probe.PRESENT:
            return Found.unknown(
                f"{parent.path}: neither the root nor a persistent directory"
            )
    with _locked(parent, DIRS_REGISTRY, Journal.MAX_BYTES) as reg:
        if reg is None:
            return Found.unknown(f"{parent.path}: directory registry not locked")
        try:
            os.mkdir(name, 0o700, dir_fd=parent.fd)
            created = True
        except FileExistsError:
            created = False
        except OSError as exc:
            return Found.unknown(f"{parent.path}/{name}: {exc.strerror or exc}")
        got = parent.open_dir(name)
        if got.state is Probe.ABSENT:
            return Found.unknown(f"{parent.path}/{name}: vanished after its mkdir")
        if got.state is not Probe.PRESENT or got.value is None:
            return got
        vd = got.value
        why = _persistent_why(reg, vd, name, created)
        if why:
            vd.close()
            return Found.unknown(f"{parent.path}/{name}: {why}")
        return Found.present(vd)


def _persistent_why(reg: _Locked, vd: VerifiedDir, name: str, created: bool) -> str:
    """Why ``vd`` (``name`` in the registry's directory) cannot be a
    persistent directory, else ``""`` (marked now if it was not)."""
    mark = vd.read_regular(PERSISTENT_MARK, max_bytes=64)
    if mark.state is Probe.PRESENT:
        return ""
    if mark.state is Probe.UNKNOWN:
        return f"its persistent mark is not the worker's file: {mark.why}"
    if not created:
        raw = reg.read()
        if raw is None:
            return "the directory registry is unreadable"
        try:
            made = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
        except ValueError:
            return "the directory registry is malformed"
        for entry in made:
            if (
                isinstance(entry, dict)
                and entry.get("name") == name
                and (entry.get("dev"), entry.get("ino")) == (vd.dev, vd.ino)
            ):
                return "made by an attempt (journalled): never persistent"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(PERSISTENT_MARK, flags, 0o600, dir_fd=vd.fd)
    except OSError as exc:
        return f"not marked ({exc.strerror or exc})"
    os.close(fd)
    return ""


def new_attempt_dir(
    ctx: MetaPort, todo_id: int, job_id: int, *, root: str, uid: int | None = None
) -> Found[tuple[Attempt, VerifiedDir]]:
    """A fresh attempt with NO submit intent (a launch from the poll: an
    outage relaunch, a resumed first launch) and its run dir, in this
    order: the job identity (``ctx``'s own), the verified ops root, the
    persistent ``td<todo>`` (:func:`ensure_dir`) — and only then the
    Attempt (:func:`job_attempt` ``start=True``: the persisted one, else a
    new one persisted by compare-and-set; of concurrent callers all get the
    winner BEFORE any run dir is made; an unreadable record refuses). Its
    dir ``td<todo>/<nonce>`` is created exclusively 0700 and journalled in
    ``td<todo>`` (the journal's directory); an existing one (``EEXIST``) is
    taken only by the adopt rule. An untrusted root or ``td<todo>``
    refuses before any meta write."""
    why = _job_identity(ctx, todo_id, job_id)
    if why:
        return Found.unknown(why)
    top = VerifiedDir.open_root(root, uid=uid, ops_root=True)
    if top.state is not Probe.PRESENT or top.value is None:
        return Found.unknown(f"ops root not trusted: {top.why or 'absent'}")
    with top.value as base:
        task = ensure_dir(base, f"td{todo_id}")
    if task.state is not Probe.PRESENT or task.value is None:
        return Found.unknown(f"td{todo_id} not trusted: {task.why}")
    with task.value as tdir:
        started = job_attempt(ctx, todo_id, job_id, start=True)
        if started.state is not Probe.PRESENT or started.value is None:
            return Found.unknown(started.why or "no attempt")
        attempt = started.value
        return _run_dir(Journal(tdir, attempt), tdir, attempt)


#: Sub-run nonces live one per kind, each under its OWN top-level key
#: ``land_run:<kind>`` beside the Attempt — so starting one kind is one
#: compare-and-set of that key and can never lose or rewrite another.
RUNS_META_KEY = "land_run"
_RUN_KIND = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def _run_key(kind: str) -> str:
    return f"{RUNS_META_KEY}:{kind}"


def job_run(
    ctx: MetaPort, todo_id: int, job_id: int, kind: str, *, start: bool = False
) -> Found[str]:
    """A sub-run nonce of ``kind`` (one verify run, …) persisted on the job
    under ``land_run:<kind>`` (``{todo_id, job_id, kind, nonce}``), read
    from the committed record: ``ABSENT`` none, ``UNKNOWN`` malformed,
    another job's or kind's (ids must be ``int``, never ``bool``).

    ``start=True`` mints a NEW one replacing that kind's previous by ONE
    compare-and-set from the value just read — but only from ABSENT or a
    valid record of this job and kind: a stored value that answers
    ``UNKNOWN`` is never overwritten (as :func:`job_attempt` refuses), the
    start answers ``UNKNOWN`` and changes nothing. Another kind is never
    touched; a concurrent start of the same kind wins and this one answers
    ``UNKNOWN`` (re-read). ``todo_id``/``job_id`` must be ``ctx``'s own."""
    if not _RUN_KIND.fullmatch(kind):
        raise ValueError(f"not a run kind: {kind!r}")
    why = _job_identity(ctx, todo_id, job_id)
    if why:
        return Found.unknown(why)
    now = _now(ctx)
    if now.state is not Probe.PRESENT or now.value is None:
        return Found.unknown(now.why)
    key = _run_key(kind)
    stored = _stored_run(now.value, key, todo_id, job_id, kind)
    if not start or stored.state is Probe.UNKNOWN:
        return stored
    nonce = secrets.token_hex(16)
    record = {"todo_id": todo_id, "job_id": job_id, "kind": kind, "nonce": nonce}
    if ctx.cas_meta(key, now.value.get(key), record):
        return Found.present(nonce)
    return Found.unknown(f"a concurrent start of the {kind} run won: re-read")


def _stored_run(
    meta: Mapping[str, Any], key: str, todo_id: int, job_id: int, kind: str
) -> Found[str]:
    """The run nonce stored under ``key``, judged (see :func:`job_run`)."""
    if key not in meta:
        return Found.absent()
    raw = meta[key]
    if not isinstance(raw, dict):
        return Found.unknown(f"the persisted {kind} run is malformed")
    t, j, k, n = (
        raw.get("todo_id"),
        raw.get("job_id"),
        raw.get("kind"),
        raw.get("nonce"),
    )
    if type(t) is not int or type(j) is not int or not isinstance(n, str):
        return Found.unknown(f"the persisted {kind} run is malformed")
    if (t, j, k) != (todo_id, job_id, kind):
        return Found.unknown(f"the persisted {kind} run is another job's or kind's")
    if not _NONCE_RE.fullmatch(n):
        return Found.unknown(f"the persisted {kind} run is malformed")
    return Found.present(n)


class SeamGit:
    """A :class:`GitPort` over an existing ``(args, cwd) ->
    CompletedProcess`` seam (``land_slice._git``), so its tests stand: the
    port adds ``--git-dir=<dir>`` and runs in ``/``. Pass a lambda that
    looks the seam up at call time so a test's monkeypatch is seen."""

    def __init__(
        self, seam: Callable[[list[str], Path], subprocess.CompletedProcess[str]]
    ) -> None:
        self.seam = seam

    def run(self, git_dir: str, args: Sequence[str], timeout: float) -> GitResult:
        try:
            proc = self.seam([f"--git-dir={git_dir}", *args], Path("/"))
        except (OSError, ValueError, subprocess.SubprocessError):
            return GitResult(None)
        return GitResult(proc.returncode, proc.stdout or "", proc.stderr or "")


# ------------------------------------------- the one process-wide pin source

_PIN_LOCK = threading.Lock()
_WORKER_EXES: dict[tuple[str, bool], str] = {}
_WORKER_DIRS: dict[bool, list[str]] = {}
_WORKER_UNPINNED: dict[tuple[str, bool], str] = {}


def worker_pins(names: Iterable[str] = ("git",), *, root_only: bool = False) -> Pins:
    """THE pin source: each tool resolved ONCE per process and policy (call
    it at worker start), from :data:`TRUSTED_DIRS`, never ``PATH``; later
    calls answer from that resolution. ``root_only=True`` is the
    coordinator's pin-source rule for the host lander (7a-3d's
    ``_probe_pin``): the tool, its directory and every ancestor owned by
    root alone — the service account's own directories do not count.
    Returns every tool pinned so far under that policy. Raises
    :class:`Unpinned` — the same answer every time — for a tool that could
    not be pinned."""
    owners = frozenset({0}) if root_only else None
    with _PIN_LOCK:
        dirs = _WORKER_DIRS.setdefault(root_only, [])
        for name in names:
            key = (name, root_only)
            if key in _WORKER_EXES:
                continue
            if key in _WORKER_UNPINNED:
                raise Unpinned(_WORKER_UNPINNED[key])
            try:
                got = pin_executables([name], owners=owners)
            except Unpinned as exc:
                _WORKER_UNPINNED[key] = str(exc)
                raise
            _WORKER_EXES[key] = got[name]
            for d in got.dirs:
                if d not in dirs:
                    dirs.append(d)
        exes = {n: p for (n, ro), p in _WORKER_EXES.items() if ro is root_only}
        return Pins(exes, tuple(dirs))


# ------------------------------------------- credentialed fetch via ops


@dataclass(frozen=True)
class _Repo:
    """A worker-owned repository directory as VERIFIED: its canonical path
    (every component walked without following a link and trusted by the
    root rule — owned by root or the worker, writable by nobody else
    unless root-owned and sticky — so nobody but root or the worker can
    make that path name another directory) and the inode it named."""

    path: str
    dev: int
    ino: int


def _worker_repo(path: str) -> Found[_Repo]:
    """``path`` as a worker-owned repository (``UNKNOWN`` with why, else):
    not in a candidate account's area (``run_as.path_account``, as
    ``_slice_ws._fetch_via_ops`` checks); resolved ONCE by the root rule
    (:func:`canonical_root`), then opened from ``/`` component by component
    (:meth:`VerifiedDir.open_root`: no link followed, no ancestor another
    account could replace); the directory itself the worker's and not
    group/other-writable."""
    from precis.utils import run_as

    if not os.path.isabs(path):
        return Found.unknown(f"{path!r}: not an absolute path")
    canon = canonical_root(path.rstrip("/") or "/")
    if canon.state is not Probe.PRESENT or canon.value is None:
        return Found.unknown(f"{path}: {canon.why}")
    real = canon.value
    try:
        if run_as.path_account(Path(real)) is not None:
            return Found.unknown(f"{real}: in a candidate account's area")
    except OSError as exc:
        return Found.unknown(f"{real}: {exc.strerror or exc}")
    got = VerifiedDir.open_root(real)
    if got.state is not Probe.PRESENT or got.value is None:
        return Found.unknown(f"{real}: {got.why or 'absent'}")
    with got.value as vd:
        why = _trusted_st(_fstat(vd.fd), vd.uid)
        if why:
            return Found.unknown(f"{real}: not the worker's own directory ({why})")
        return Found.present(_Repo(real, vd.dev, vd.ino))


def _still(repo: _Repo) -> bool:
    """The verified path still names the verified directory (re-walked by
    the same rule)."""
    got = VerifiedDir.open_root(repo.path)
    if got.state is not Probe.PRESENT or got.value is None:
        return False
    with got.value as vd:
        return (vd.dev, vd.ino) == (repo.dev, repo.ino)


def fetch_via_ops(
    journal: Journal,
    git: GitPort,
    cred_git: GitPort,
    ops_parent: VerifiedDir,
    hub: str,
    url: str,
    src: str,
    *,
    expect: str | None = None,
) -> Found[str]:
    """Bring ``src`` of ``url`` into ``hub`` writing ONLY the hub's
    ``FETCH_HEAD`` (as ``_slice_ws._fetch_via_ops`` does, minus its forced
    destination ref). The credential rides ``cred_git`` — a port the
    caller built with it (a PARAMETER; nothing here reads the environment
    for one) — and ONLY for an ``https://`` remote; a local source (a path
    or ``file://``) is fetched with the plain ``git``. Either way the
    remote fetch goes into a fresh ops repository this attempt creates
    (exclusive, journalled, removed after) that borrows the hub's objects;
    the hub then fetches from the ops repository with the plain ``git``.

    Paths: the hub and a local source are verified ONCE
    (:func:`_worker_repo`: canonical, every ancestor unreplaceable by
    another account, worker-owned) and git is given THAT verified path,
    never the spelling passed in; the inode is re-checked before and after
    each transfer. Answers the sha the fetch brought, compared with
    ``expect`` when given; create the destination with :func:`create_ref`."""
    if not url or url.startswith("-") or not src or src.startswith(("-", "+")):
        raise ValueError("url and source must be plain")
    if ":" in src:
        raise ValueError("a source refspec has no destination here")
    if expect is not None:
        _check_sha(expect)
    # _slice_ws._fetch_via_ops's guard, kept: the hub and a local source
    # are the WORKER's (never a candidate account's), and a remote source
    # is https only — the one transport the credential is meant for.
    hub_repo = _worker_repo(hub)
    if hub_repo.state is not Probe.PRESENT or hub_repo.value is None:
        return Found.unknown(
            f"worker fetch requires a worker-owned hub: {hub_repo.why}"
        )
    local: _Repo | None = None
    if "://" in url and not url.startswith("file://"):
        if not url.startswith("https://"):
            return Found.unknown(f"{url!r}: the credential goes to https remotes only")
    else:
        got = _worker_repo(url.removeprefix("file://"))
        if got.state is not Probe.PRESENT or got.value is None:
            return Found.unknown(
                f"worker fetch requires a worker-owned source: {got.why}"
            )
        local = got.value
    ops = make_dir(journal, ops_parent, f"ops-{secrets.token_hex(8)}")
    if ops is None:
        return Found.unknown("no ops repository")
    try:
        return _fetch_through(
            git, cred_git, ops_parent, ops, hub_repo.value, url, local, src, expect
        )
    finally:
        remove_path(journal, ops_parent, ops)


def _fetch_through(
    git: GitPort,
    cred_git: GitPort,
    ops_parent: VerifiedDir,
    ops: OwnedPath,
    hub: _Repo,
    url: str,
    local: _Repo | None,
    src: str,
    expect: str | None,
) -> Found[str]:
    path = f"{ops_parent.path}/{ops.name}"
    ops_repo = _Repo(path, ops.dev, ops.ino)
    if not _still(ops_repo):
        return Found.unknown("the ops repository is not the one made")
    if git.run(path, ["init", "--bare", "-q", path], GIT_SECONDS).rc != 0:
        return Found.unknown("ops repository init failed")
    # Borrow the hub's objects (a partial fetch), through the verified handle.
    info = ops_parent.open_dir(f"{ops.name}/objects/info")
    if info.state is not Probe.PRESENT or info.value is None:
        return Found.unknown("ops objects/info unreadable")
    with info.value as idir:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open("alternates", flags, 0o600, dir_fd=idir.fd)
            try:
                os.write(fd, f"{hub.path}/objects\n".encode())
            finally:
                os.close(fd)
        except OSError:
            return Found.unknown("ops alternates not written")
    # the credential only for an https remote; a local source is the
    # verified path, fetched with the plain git
    if local is not None:
        remote_git, source = git, local.path
        if not _still(local):
            return Found.unknown("the local source moved after it was verified")
    else:
        remote_git, source = cred_git, url
    res = remote_git.run(
        path,
        [
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--refmap=",
            "--",
            source,
            src,
        ],
        GIT_SECONDS * 4,
    )
    if res.rc != 0:
        return Found.unknown(f"fetch {src} from the remote: rc {res.rc}")
    if local is not None and not _still(local):
        return Found.unknown("the local source moved during the fetch")
    head = git.run(path, ["rev-parse", "--verify", "FETCH_HEAD^{commit}"], GIT_SECONDS)
    sha = head.out.strip()
    if head.rc != 0 or not _SHA_RE.fullmatch(sha):
        return Found.unknown("ops FETCH_HEAD unreadable")
    if expect is not None and sha != expect:
        return Found.unknown(f"fetched {sha[:12]}, expected {expect[:12]}")
    zero = "0" * len(sha)
    made = git.run(
        path, ["update-ref", "--no-deref", "refs/heads/fetched", sha, zero], GIT_SECONDS
    )
    if made.rc != 0:
        return Found.unknown("ops ref not created")
    if not _still(hub):
        return Found.unknown("the hub moved after it was verified")
    into = git.run(
        hub.path,
        [
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--refmap=",
            "--",
            path,
            "refs/heads/fetched",
        ],
        GIT_SECONDS * 4,
    )
    if into.rc != 0:
        return Found.unknown("hub fetch from the ops repository failed")
    if not _still(hub):
        return Found.unknown("the hub moved during the fetch")
    got = git.run(
        hub.path, ["rev-parse", "--verify", "FETCH_HEAD^{commit}"], GIT_SECONDS
    )
    if got.rc != 0 or got.out.strip() != sha:
        return Found.unknown("the hub's FETCH_HEAD is not the fetched commit")
    return Found.present(sha)


# ------------------------------------------------------------------ CLI


def _default_ops_root() -> str:
    """``run_slice.ops_root``'s default spelling, without creating it."""
    base = os.environ.get("PRECIS_SLICE_OPS_DIR", "").strip()
    return base or os.path.join(tempfile.gettempdir(), "precis-slice-ops")


def check_root(configured: str, *, uid: int | None = None) -> tuple[bool, list[str]]:
    """The read-only verdict on a host's ops root: ``(trusted, lines)``.
    Resolves the configured spelling once (as a worker does at start),
    walks it under the trust rule, then judges each existing child
    directory as the worker would before using it."""
    uid = os.getuid() if uid is None else uid
    resolved = canonical_root(configured)
    lines = [f"configured: {configured}"]
    if resolved.state is not Probe.PRESENT or resolved.value is None:
        lines.append(f"verdict: refused: {resolved.why}")
        return False, lines
    canonical = resolved.value
    lines += [f"canonical:  {canonical}", f"worker uid: {uid}"]
    got = VerifiedDir.open_root(canonical, uid=uid)
    if got.state is Probe.ABSENT:
        lines.append("verdict: refused: the root does not exist")
        return False, lines
    if got.state is not Probe.PRESENT or got.value is None:
        lines.append(f"verdict: refused: {got.why}")
        return False, lines
    lines.append("verdict: trusted")
    with got.value as root:
        try:
            names = sorted(os.listdir(root.fd))
        except OSError as exc:
            lines.append(f"children: unreadable ({exc.strerror or exc})")
            return True, lines
        for name in names[:200]:
            seen = root.stat_entry(name)
            if seen.state is not Probe.PRESENT or seen.value is None:
                continue
            if not stat.S_ISDIR(seen.value.st_mode):
                # a link or file squatting a name (``land-bindings`` …) is
                # listed as untrusted, never skipped
                if stat.S_ISREG(seen.value.st_mode):
                    continue  # a record or journal, judged where it is read
                kind = (
                    "a symlink"
                    if stat.S_ISLNK(seen.value.st_mode)
                    else "not a directory or file"
                )
                lines.append(f"  child {name}: refused: {kind}")
                continue
            why = _trusted_st(seen.value, uid)
            lines.append(f"  child {name}: {'ok' if not why else 'refused: ' + why}")
    return True, lines


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m precis.workers.land_owned")
    ap.add_argument(
        "--check-root",
        nargs="?",
        const="",
        metavar="PATH",
        help="judge an ops root (default: this host's slice ops root); read-only",
    )
    args = ap.parse_args(argv)
    if args.check_root is None:
        ap.print_help()
        return 2
    ok, lines = check_root(args.check_root or _default_ops_root())
    print("\n".join(lines))
    return 0 if ok else 1


__all__ = [
    "ATTEMPT_META_KEY",
    "COMPOSE_PROJECT_LABEL",
    "DIRS_REGISTRY",
    "LOCK_SECONDS",
    "NONCE_LABEL",
    "PERSISTENT_MARK",
    "RUNS_META_KEY",
    "SUBMIT_ATTEMPT_KEY",
    "TRUSTED_DIRS",
    "Attempt",
    "DockerPort",
    "Found",
    "GitPort",
    "GitResult",
    "Journal",
    "MetaPort",
    "OwnedDocker",
    "OwnedPath",
    "OwnedRef",
    "OwnedWorktree",
    "PinnedDocker",
    "PinnedGit",
    "Pins",
    "Probe",
    "Removal",
    "SeamGit",
    "Unpinned",
    "VerifiedDir",
    "adopt_attempt",
    "canonical_root",
    "check_root",
    "child_env",
    "claim_compose",
    "claim_docker",
    "claim_worktree",
    "close_journal",
    "compose_project",
    "compose_vacant",
    "create_attempt_dir",
    "create_file",
    "create_ref",
    "delete_git_ref",
    "docker_has",
    "ensure_dir",
    "ensure_ops_child",
    "evidence_line",
    "fetch_commit",
    "fetch_via_ops",
    "job_attempt",
    "job_run",
    "make_dir",
    "new_attempt_dir",
    "open_attempt",
    "open_parent",
    "pin_executables",
    "read_evidence",
    "read_record",
    "ref_state",
    "release_docker",
    "remove_docker",
    "remove_path",
    "remove_worktree",
    "restart_attempt",
    "worker_pins",
    "write_record",
]


if __name__ == "__main__":
    raise SystemExit(main())
