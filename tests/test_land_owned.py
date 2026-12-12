"""The lander's owned-object primitive (gr8888659, lane 7a-3p).

Each test is a first-round review probe of 7a-3b/c/d turned around (the
``# <review>`` tag names it; scratch/HANDOFF.md maps them). No docker, no
network, no host: docker and git sit behind fakes of their one small
interface; paths use a real tmp filesystem; the pinned-executable tests run
stub scripts; a few tests drive a REAL local git (tmp repos only) to pin
the exact create-only and no-ref-fetch argv.
"""

from __future__ import annotations

import ast
import errno
import inspect
import json
import os
import stat
import subprocess
import sys
import threading
from collections.abc import Iterable, Sequence
from dataclasses import asdict
from pathlib import Path

import pytest

from precis import jobrun
from precis.testing import jobrun as _job_fixtures
from precis.workers import land_git
from precis.workers import land_owned as lo
from precis.workers.land_owned import Found, Probe, Removal

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX-only: fcntl locks, FIFOs, flock"
)

SHA_A = "a" * 40
SHA_B = "b" * 40
ZERO = "0" * 40
ENDPOINT = "unix:///run/land-docker.sock"


# ------------------------------------------------------------------ fakes


class FakeGit:
    """Models the git verbs the primitive uses on an in-memory ref table."""

    def __init__(self) -> None:
        self.refs: dict[str, dict[str, str]] = {}
        self.calls: list[list[str]] = []
        self.fail: set[str] = set()  # verbs that fail (rc 128)
        self.hang: set[str] = set()  # verbs that time out (rc None)
        self.fetched: dict[str, str] = {}  # remote src -> sha
        self.on_call: list = []

    def run(self, git_dir: str, args: Sequence[str], timeout: float) -> lo.GitResult:
        args = list(args)
        self.calls.append(args)
        for hook in self.on_call:
            hook(git_dir, args)
        verb = args[0]
        if verb in self.hang:
            return lo.GitResult(None)
        if verb in self.fail:
            return lo.GitResult(128)
        refs = self.refs.setdefault(git_dir, {})
        if verb == "for-each-ref":
            pat = args[-1]
            out = "".join(
                f"{r} {s}\n"
                for r, s in sorted(refs.items())
                if r == pat or r.startswith(pat + "/")
            )
            return lo.GitResult(0, out)
        if verb == "update-ref":
            rest = [a for a in args[1:] if a not in ("--no-deref",)]
            if rest[0] == "-m":
                rest = rest[2:]
            if rest[0] == "-d":
                ref, old = rest[1], rest[2]
                if refs.get(ref) != old:
                    return lo.GitResult(1)
                del refs[ref]
                return lo.GitResult(0)
            ref, new, old = rest
            if set(old) == {"0"}:
                if ref in refs:
                    return lo.GitResult(1)
            elif refs.get(ref) != old:
                return lo.GitResult(1)
            refs[ref] = new
            return lo.GitResult(0)
        if verb == "fetch":
            src = args[-1]
            if src not in self.fetched:
                return lo.GitResult(1)
            refs["FETCH_HEAD"] = self.fetched[src]
            return lo.GitResult(0)
        if verb == "rev-parse":
            sha = refs.get("FETCH_HEAD")
            return lo.GitResult(0, sha + "\n") if sha else lo.GitResult(128)
        raise AssertionError(f"unexpected git {args}")


class FakeDocker:
    """Objects per kind: id -> labels. ``broken`` kinds fail their listing
    (an inspect/ls failure, a daemon timeout)."""

    def __init__(self, endpoint: str = ENDPOINT) -> None:
        self.endpoint = endpoint
        self.objects: dict[str, dict[str, dict[str, str]]] = {
            "container": {},
            "network": {},
            "volume": {},
        }
        self.broken: set[str] = set()
        self.removed: list[tuple[str, str]] = []

    def ls(self, kind: str, filters: Sequence[str]) -> list[str] | None:
        if kind in self.broken:
            return None
        out = []
        for ident, labels in self.objects[kind].items():
            ok = True
            for f in filters:
                key, _, val = f.partition("=")
                if key in ("id", "name"):
                    ok &= ident.startswith(val) if key == "id" else val in ident
                elif key == "label":
                    lk, _, lv = val.partition("=")
                    ok &= labels.get(lk) == lv
            if ok:
                out.append(ident)
        return out

    def rm(self, kind: str, ident: str) -> bool:
        if kind in self.broken or ident not in self.objects[kind]:
            return False
        del self.objects[kind][ident]
        self.removed.append((kind, ident))
        return True


# ------------------------------------------------------------- fixtures


_OPS_ROOT: dict[str, bool] = (
    {"ops_root": True}
    if "ops_root" in inspect.signature(lo.VerifiedDir.open_root).parameters
    else {}
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    base = tmp_path.resolve() / "ops"
    base.mkdir(mode=0o700)
    base.chmod(0o700)
    return base


@pytest.fixture
def vdir(root: Path):
    # the configured ops root (ops_root=True grants making persistent dirs
    # in it; the keyword exists from the rule-C closing round on)
    got = lo.VerifiedDir.open_root(str(root), **_OPS_ROOT)
    assert got.state is Probe.PRESENT and got.value is not None
    with got.value as handle:
        yield handle


@pytest.fixture
def attempt() -> lo.Attempt:
    return lo.Attempt.new(42, 901)


@pytest.fixture
def journal(vdir: lo.VerifiedDir, attempt: lo.Attempt) -> lo.Journal:
    return lo.Journal(vdir, attempt)


def _held(journal: lo.Journal) -> list:
    got = journal.entries()
    return [] if got.state is Probe.ABSENT else list(got.value or [])


# ------------------------------------------------------- 1. tri-state


def test_no_answer_has_a_truth_value() -> None:
    # every review: UNKNOWN must never fall through an `if not present:`
    for value in (
        Probe.UNKNOWN,
        Probe.ABSENT,
        Found.unknown("x"),
        Found.absent(),
        Removal.GONE,
    ):
        with pytest.raises(TypeError):
            bool(value)
        with pytest.raises(TypeError):
            if value:  # pragma: no cover - raises
                pass


def test_a_failed_listing_is_unknown_never_absent() -> None:
    # rv-7a3b #3: _project_containers returned [] when inspect failed
    docker = FakeDocker()
    docker.broken.add("container")
    assert lo.compose_project(docker, "land-td42", endpoint=ENDPOINT) is Probe.UNKNOWN
    att = lo.Attempt.new(1, 2)
    assert (
        lo.docker_has(docker, "container", "c1", att, endpoint=ENDPOINT)
        is Probe.UNKNOWN
    )


def test_an_occupied_project_is_present_even_when_another_listing_fails() -> None:
    docker = FakeDocker()
    docker.objects["container"]["c1"] = {lo.COMPOSE_PROJECT_LABEL: "land-td42"}
    docker.broken.add("volume")
    assert lo.compose_project(docker, "land-td42", endpoint=ENDPOINT) is Probe.PRESENT


def test_a_network_only_project_is_present() -> None:
    # rv-7a3b #3: networks were not checked
    docker = FakeDocker()
    docker.objects["network"]["n1"] = {lo.COMPOSE_PROJECT_LABEL: "land-td42"}
    assert lo.compose_project(docker, "land-td42", endpoint=ENDPOINT) is Probe.PRESENT
    assert (
        lo.compose_project(FakeDocker(), "land-td42", endpoint=ENDPOINT) is Probe.ABSENT
    )


def test_another_docker_daemon_is_unknown() -> None:
    # rv-7a3b #5: the probe could certify absence on the wrong daemon
    docker = FakeDocker(endpoint="unix:///other.sock")
    att = lo.Attempt.new(1, 2)
    assert lo.compose_project(docker, "land-td42", endpoint=ENDPOINT) is Probe.UNKNOWN
    assert (
        lo.docker_has(docker, "volume", "v1", att, endpoint=ENDPOINT) is Probe.UNKNOWN
    )


def test_a_git_timeout_or_failure_is_unknown() -> None:
    git = FakeGit()
    git.hang.add("for-each-ref")
    assert lo.ref_state(git, "/g", "refs/heads/x").state is Probe.UNKNOWN
    git = FakeGit()
    git.fail.add("for-each-ref")
    assert lo.ref_state(git, "/g", "refs/heads/x").state is Probe.UNKNOWN


def test_ref_state_matches_the_exact_ref_not_a_prefix() -> None:
    git = FakeGit()
    git.refs["/g"] = {"refs/heads/x/y": SHA_A}
    assert lo.ref_state(git, "/g", "refs/heads/x").state is Probe.ABSENT
    git.refs["/g"]["refs/heads/x2"] = SHA_A
    assert lo.ref_state(git, "/g", "refs/heads/x").state is Probe.ABSENT


# ------------------------------------------------- 2. creation proof


def test_a_file_that_exists_is_not_ours(vdir, journal, root: Path) -> None:
    (root / "exit").write_text("0\n", encoding="utf-8")
    assert lo.create_file(journal, vdir, "exit", b"1\n") is None
    assert (root / "exit").read_text(encoding="utf-8") == "0\n"
    assert journal.entries().state is Probe.ABSENT


def test_an_existing_empty_directory_is_not_ours(vdir, journal, root: Path) -> None:
    # FLEET (b): `git worktree add` accepts an existing EMPTY directory
    (root / "pr-tree").mkdir()
    assert lo.make_dir(journal, vdir, "pr-tree") is None
    assert _held(journal) == []
    owned = lo.make_dir(journal, vdir, "pr-tree-2")
    assert owned is not None and owned.is_dir
    assert journal.holds(owned) is Probe.PRESENT


def test_an_existing_mirror_dir_is_not_ours(vdir, journal, root: Path) -> None:
    # rv-7a3b #4 / FLEET (e): _init_bare accepts an existing repo
    (root / "mirror-j901.git").mkdir()
    (root / "mirror-j901.git" / "HEAD").write_text(
        "ref: refs/heads/main\n", encoding="utf-8"
    )
    assert lo.make_dir(journal, vdir, "mirror-j901.git") is None
    assert _held(journal) == []
    assert (root / "mirror-j901.git" / "HEAD").exists()


def test_create_ref_journals_only_what_it_created(journal) -> None:
    git = FakeGit()
    owned = lo.create_ref(journal, git, "/g", "refs/heads/land-pr-7", SHA_A)
    assert owned == lo.OwnedRef("/g", "refs/heads/land-pr-7", SHA_A)
    assert journal.holds(owned) is Probe.PRESENT
    upd = [c for c in git.calls if c[0] == "update-ref"][0]
    assert upd[-3:] == ["refs/heads/land-pr-7", SHA_A, ZERO]


def test_an_existing_ref_is_not_ours(journal) -> None:
    # rv-7a3b #2: import_legacy returned an already-present ref, journalled
    git = FakeGit()
    git.refs["/g"] = {"refs/heads/legacy/td42": SHA_A}
    assert lo.create_ref(journal, git, "/g", "refs/heads/legacy/td42", SHA_A) is None
    assert _held(journal) == []
    assert git.refs["/g"]["refs/heads/legacy/td42"] == SHA_A


def test_a_ref_another_job_creates_after_our_check_is_not_ours(journal) -> None:
    # rv-7a3b #1/#2: absence checked, then another worker creates the ref
    git = FakeGit()
    ref = "refs/heads/land-pr-7"
    assert lo.ref_state(git, "/g", ref).state is Probe.ABSENT

    def race(git_dir: str, args: list[str]) -> None:
        if args[0] == "update-ref" and ref not in git.refs.setdefault(git_dir, {}):
            git.refs[git_dir][ref] = SHA_B

    git.on_call.append(race)
    assert lo.create_ref(journal, git, "/g", ref, SHA_A) is None
    assert _held(journal) == []
    git.on_call.clear()
    assert git.refs["/g"][ref] == SHA_B


def test_a_moved_ref_is_not_deleted(journal) -> None:
    git = FakeGit()
    owned = lo.create_ref(journal, git, "/g", "refs/heads/p", SHA_A)
    assert owned is not None
    git.refs["/g"]["refs/heads/p"] = SHA_B  # someone moved it
    assert lo.delete_git_ref(journal, git, owned) is Removal.REFUSED
    assert git.refs["/g"]["refs/heads/p"] == SHA_B
    git.refs["/g"]["refs/heads/p"] = SHA_A
    assert lo.delete_git_ref(journal, git, owned) is Removal.REMOVED
    assert lo.delete_git_ref(journal, git, owned) is Removal.REFUSED


def test_an_unjournalled_ref_is_never_deleted(journal, vdir) -> None:
    git = FakeGit()
    git.refs["/g"] = {"refs/heads/p": SHA_A}
    forged = lo.OwnedRef("/g", "refs/heads/p", SHA_A)
    assert lo.delete_git_ref(journal, git, forged) is Removal.REFUSED
    other = lo.Journal(vdir, lo.Attempt.new(42, 901))  # same job, other attempt
    assert other._record(forged)
    assert lo.delete_git_ref(journal, git, forged) is Removal.REFUSED
    assert git.refs["/g"] == {"refs/heads/p": SHA_A}


def test_fetch_writes_no_ref_and_compares_the_fetched_object() -> None:
    # rv-7a3d #1: compare the FETCHED object, not a re-resolved name
    git = FakeGit()
    git.fetched["refs/heads/main"] = SHA_B
    got = lo.fetch_commit(git, "/g", "origin", "refs/heads/main", expect=SHA_A)
    assert got.state is Probe.UNKNOWN
    got = lo.fetch_commit(git, "/g", "origin", "refs/heads/main", expect=SHA_B)
    assert got.state is Probe.PRESENT and got.value == SHA_B
    fetch = [c for c in git.calls if c[0] == "fetch"][0]
    assert "--refmap=" in fetch and ":" not in fetch[-1]
    with pytest.raises(ValueError):
        lo.fetch_commit(git, "/g", "origin", "+refs/heads/main:refs/heads/main")


def test_a_docker_create_proves_ownership_only_with_our_nonce(journal) -> None:
    docker = FakeDocker()
    nonce = journal.attempt.nonce
    docker.objects["network"]["n-ours"] = {lo.NONCE_LABEL: nonce}
    docker.objects["network"]["n-theirs"] = {lo.NONCE_LABEL: "f" * 32}
    docker.objects["network"]["n-bare"] = {}
    assert lo.claim_docker(journal, docker, "network", "n-theirs") is None
    assert lo.claim_docker(journal, docker, "network", "n-bare") is None
    assert lo.claim_docker(journal, docker, "network", "n-gone") is None
    owned = lo.claim_docker(journal, docker, "network", "n-ours")
    assert owned == lo.OwnedDocker(
        ENDPOINT, "network", "n-ours", f"{lo.NONCE_LABEL}={nonce}"
    )
    assert _held(journal) == [owned]


def test_docker_cleanup_rechecks_the_nonce_by_recorded_id(journal) -> None:
    docker = FakeDocker()
    nonce = journal.attempt.nonce
    docker.objects["container"]["c1"] = {lo.NONCE_LABEL: nonce}
    owned = lo.claim_docker(journal, docker, "container", "c1")
    assert owned is not None
    # the recorded id now answers with another attempt's label: refused
    docker.objects["container"]["c1"] = {lo.NONCE_LABEL: "e" * 32}
    assert lo.remove_docker(journal, docker, owned) is Removal.REFUSED
    assert "c1" in docker.objects["container"]
    # the daemon cannot be asked: refused
    docker.objects["container"]["c1"] = {lo.NONCE_LABEL: nonce}
    docker.broken.add("container")
    assert lo.remove_docker(journal, docker, owned) is Removal.REFUSED
    docker.broken.clear()
    # a port on another daemon: refused
    elsewhere = FakeDocker(endpoint="unix:///other.sock")
    elsewhere.objects["container"]["c1"] = {lo.NONCE_LABEL: nonce}
    assert lo.remove_docker(journal, elsewhere, owned) is Removal.REFUSED
    assert "c1" in elsewhere.objects["container"]
    assert lo.remove_docker(journal, docker, owned) is Removal.REMOVED
    assert docker.removed == [("container", "c1")]
    assert lo.remove_docker(journal, docker, owned) is Removal.REFUSED


def test_a_journal_that_cannot_be_written_leaves_nothing_owned(
    vdir, attempt, root: Path
) -> None:
    journal = lo.Journal(vdir, attempt)
    os.mkfifo(root / journal.name)  # not a regular file: record() refuses
    assert lo.create_file(journal, vdir, "made", b"x") is None
    assert not (root / "made").exists()
    assert lo.make_dir(journal, vdir, "made-dir") is None
    assert not (root / "made-dir").exists()
    git = FakeGit()
    assert lo.create_ref(journal, git, "/g", "refs/heads/q", SHA_A) is None
    assert git.refs["/g"] == {}


def test_a_failed_create_never_removes_by_name(
    vdir, journal, root: Path, monkeypatch
) -> None:
    # FLEET audit: the undo of a half-written create removed by NAME; a file
    # swapped in at that name between create and undo must survive
    real_write = os.write

    def swap_then_fail(fd: int, data: bytes | memoryview) -> int:
        os.rename(root / "exit", root / "exit.ours")
        (root / "exit").write_text("foreign\n", encoding="utf-8")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "write", swap_then_fail)
    assert lo.create_file(journal, vdir, "exit", b"0\n") is None
    monkeypatch.setattr(os, "write", real_write)
    assert (root / "exit").read_text(encoding="utf-8") == "foreign\n"
    assert journal.entries().state is Probe.ABSENT


def test_write_record_never_renames_or_removes_a_swapped_temp(
    vdir, root: Path, monkeypatch
) -> None:
    real_write = os.write

    def write_then_swap(fd: int, data: bytes | memoryview) -> int:
        n = real_write(fd, data)
        (tmp,) = [p for p in root.iterdir() if p.name.endswith(".tmp")]
        os.rename(tmp, root / "moved.tmp.ours")
        tmp.write_text('{"forged": true}', encoding="utf-8")
        return n

    monkeypatch.setattr(os, "write", write_then_swap)
    assert lo.write_record(vdir, "binding.json", {"tree": "/t"}) is False
    monkeypatch.setattr(os, "write", real_write)
    assert not (root / "binding.json").exists()
    forged = [p for p in root.iterdir() if p.name.startswith(".binding.json.")]
    assert (
        len(forged) == 1 and forged[0].read_text(encoding="utf-8") == '{"forged": true}'
    )


def test_a_corrupt_journal_removes_nothing(vdir, journal, root: Path) -> None:
    owned = lo.create_file(journal, vdir, "made", b"x")
    assert owned is not None
    with open(root / journal.name, "a", encoding="utf-8") as fh:
        fh.write("{not json\n")
    assert journal.holds(owned) is Probe.UNKNOWN
    assert lo.remove_path(journal, vdir, owned) is Removal.REFUSED
    assert (root / "made").exists()


def test_a_mistyped_journal_entry_makes_the_journal_unknown(
    vdir, journal, root: Path
) -> None:
    owned = lo.create_file(journal, vdir, "made", b"x")
    assert owned is not None
    line = (
        (root / journal.name)
        .read_text(encoding="utf-8")
        .replace(f'"ino": {owned.ino}', f'"ino": "{owned.ino}"')
    )
    (root / journal.name).write_text(line, encoding="utf-8")
    assert journal.holds(owned) is Probe.UNKNOWN


def test_a_previous_attempts_journal_entries_are_not_ours(vdir, root: Path) -> None:
    first = lo.Journal(vdir, lo.Attempt.new(42, 901))
    owned = lo.create_file(first, vdir, "attempt-1", b"x")
    assert owned is not None
    second = lo.Journal(vdir, lo.Attempt.new(42, 901))
    assert second.holds(owned) is Probe.ABSENT
    assert lo.remove_path(second, vdir, owned) is Removal.REFUSED
    assert (root / "attempt-1").exists()


# ------------------------------------------------------------ 3. paths


def test_a_symlink_at_any_component_is_refused(tmp_path: Path, root: Path) -> None:
    # rv-7a3c #1/#3, rva-7a3c #1/#2: abspath string checks and symlinked ancestors
    victim = tmp_path.resolve() / "victim"
    (victim / "nested").mkdir(parents=True)
    (root / "td42").mkdir()
    (root / "td42" / "sub").symlink_to(victim / "nested")
    (tmp_path / "link-root").symlink_to(root)
    assert (
        lo.VerifiedDir.open_root(str(tmp_path.resolve() / "link-root")).state
        is Probe.UNKNOWN
    )
    got = lo.VerifiedDir.open_root(str(root))
    assert got.value is not None
    with got.value as vd:
        assert vd.open_dir("td42/sub").state is Probe.UNKNOWN
        assert vd.open_dir("td42").state is Probe.PRESENT
        assert vd.open_dir("td43").state is Probe.ABSENT
        for bad in ("td42/sub/..", "../ops", "td42/./sub", "/etc"):
            with pytest.raises(ValueError):
                vd.open_dir(bad)


def test_a_non_canonical_root_is_refused(root: Path) -> None:
    assert lo.VerifiedDir.open_root(str(root) + "/../ops").state is Probe.UNKNOWN
    assert lo.VerifiedDir.open_root("relative/ops").state is Probe.UNKNOWN


def test_a_group_writable_component_is_refused(root: Path) -> None:
    (root / "shared").mkdir()
    (root / "shared").chmod(0o775)
    got = lo.VerifiedDir.open_root(str(root))
    assert got.value is not None
    with got.value as vd:
        assert vd.open_dir("shared").state is Probe.UNKNOWN
    root.chmod(0o777)
    try:
        assert lo.VerifiedDir.open_root(str(root)).state is Probe.UNKNOWN
    finally:
        root.chmod(0o700)


def test_a_symlinked_file_is_refused(vdir, tmp_path: Path, root: Path) -> None:
    target = tmp_path / "foreign-exit"
    target.write_text("0\n", encoding="utf-8")
    (root / "exit").symlink_to(target)
    assert vdir.read_regular("exit").state is Probe.UNKNOWN


def test_a_fifo_is_refused_without_being_opened(vdir, root: Path, monkeypatch) -> None:
    # rv-7a3c #5: a FIFO marker with no writer blocked the worker
    os.mkfifo(root / "marker")
    opened: list[str] = []
    real_open = os.open

    def spy(path, flags, *a, **kw):
        opened.append(str(path))
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(os, "open", spy)
    out: list[Found[bytes]] = []
    t = threading.Thread(
        target=lambda: out.append(vdir.read_regular("marker")), daemon=True
    )
    t.start()
    t.join(5)
    assert not t.is_alive(), "reading a FIFO blocked"
    assert out[0].state is Probe.UNKNOWN
    assert "marker" not in opened


def test_a_device_is_refused() -> None:
    got = lo.VerifiedDir.open_root("/dev", uid=0)
    if got.state is not Probe.PRESENT:
        pytest.skip("/dev is not a root-owned, non-writable directory here")
    assert got.value is not None
    with got.value as dev:
        assert dev.read_regular("null", owners={0}).state is Probe.UNKNOWN
        assert dev.read_regular("zero", owners={0}).state is Probe.UNKNOWN


def test_an_oversize_or_slow_file_is_unknown(vdir, root: Path) -> None:
    (root / "big").write_bytes(b"x" * 100)
    assert vdir.read_regular("big", max_bytes=99).state is Probe.UNKNOWN
    assert vdir.read_regular("big", max_bytes=100).state is Probe.PRESENT
    ticks = iter(range(0, 1000, 10))
    slow = vdir.read_regular("big", seconds=5, clock=lambda: float(next(ticks)))
    assert slow.state is Probe.UNKNOWN


def test_a_foreign_owner_is_unknown(vdir, root: Path) -> None:
    (root / "f").write_text("x", encoding="utf-8")
    assert vdir.read_regular("f", owners={os.getuid() + 4242}).state is Probe.UNKNOWN


def test_a_file_swapped_between_lstat_and_open_is_unknown(
    vdir, root: Path, monkeypatch
) -> None:
    (root / "exit").write_text("0\n", encoding="utf-8")
    real = lo.VerifiedDir.stat_entry

    def stat_then_swap(self, name):
        seen = real(self, name)
        os.rename(root / "exit", root / "exit.old")
        (root / "exit").write_text("1\n", encoding="utf-8")
        return seen

    monkeypatch.setattr(lo.VerifiedDir, "stat_entry", stat_then_swap)
    assert vdir.read_regular("exit").state is Probe.UNKNOWN


def test_validate_then_remove_the_same_object_after_a_name_swap(
    vdir, journal, root: Path
) -> None:
    # rv-7a3c #3: validate one spelling, remove another
    owned = lo.create_file(journal, vdir, "exit", b"0\n")
    assert owned is not None
    os.rename(root / "exit", root / "exit.moved")
    (root / "exit").write_text("foreign\n", encoding="utf-8")
    assert lo.remove_path(journal, vdir, owned) is Removal.REFUSED
    assert (root / "exit").read_text(encoding="utf-8") == "foreign\n"
    os.unlink(root / "exit")
    os.rename(root / "exit.moved", root / "exit")
    assert lo.remove_path(journal, vdir, owned) is Removal.REMOVED
    assert not (root / "exit").exists()
    assert lo.remove_path(journal, vdir, owned) is Removal.REFUSED


def test_remove_acts_on_the_handle_even_when_the_directory_is_swapped(
    tmp_path: Path, attempt
) -> None:
    base = tmp_path.resolve()
    ops = base / "ops"
    ops.mkdir(mode=0o700)
    victim = base / "victim"
    victim.mkdir()
    (victim / "tree").mkdir()
    (victim / "tree" / "precious").write_text("keep", encoding="utf-8")
    got = lo.VerifiedDir.open_root(str(ops))
    assert got.value is not None
    with got.value as vd:
        journal = lo.Journal(vd, attempt)
        owned = lo.make_dir(journal, vd, "tree")
        assert owned is not None
        (ops / "tree" / "f").write_text("ours", encoding="utf-8")
        # the checked path now leads elsewhere; the handle does not
        os.rename(ops, base / "ops.real")
        ops.symlink_to(victim)
        assert lo.remove_path(journal, vd, owned) is Removal.REMOVED
    assert (victim / "tree" / "precious").read_text(encoding="utf-8") == "keep"
    assert not (base / "ops.real" / "tree").exists()


def test_remove_needs_the_directory_it_was_made_in(tmp_path: Path, attempt) -> None:
    base = tmp_path.resolve()
    ops = base / "ops"
    ops.mkdir(mode=0o700)
    first = lo.VerifiedDir.open_root(str(ops)).value
    assert first is not None
    journal = lo.Journal(first, attempt)
    owned = lo.create_file(journal, first, "exit", b"0\n")
    assert owned is not None
    first.close()
    os.rename(ops, base / "ops.old")
    ops.mkdir(mode=0o700)
    (ops / "exit").write_text("foreign", encoding="utf-8")
    second = lo.VerifiedDir.open_root(str(ops)).value
    assert second is not None
    with second:
        # same path string, a different directory: refused
        assert (
            lo.remove_path(lo.Journal(second, attempt), second, owned)
            is Removal.REFUSED
        )
    assert (ops / "exit").read_text(encoding="utf-8") == "foreign"


def test_removing_an_owned_tree_never_follows_a_link_inside(
    vdir, journal, root: Path, tmp_path: Path
) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "precious").write_text("keep", encoding="utf-8")
    owned = lo.make_dir(journal, vdir, "probe-tree")
    assert owned is not None
    (root / "probe-tree" / "escape").symlink_to(victim)
    assert lo.remove_path(journal, vdir, owned) is Removal.REMOVED
    assert (victim / "precious").read_text(encoding="utf-8") == "keep"


def test_a_fifo_or_symlink_at_an_owned_name_is_not_removed(
    vdir, journal, root: Path
) -> None:
    owned = lo.create_file(journal, vdir, "exit", b"0\n")
    assert owned is not None
    os.unlink(root / "exit")
    os.mkfifo(root / "exit")
    assert lo.remove_path(journal, vdir, owned) is Removal.REFUSED
    assert stat.S_ISFIFO(os.lstat(root / "exit").st_mode)


# ------------------------------------------------------- 4. evidence


def test_evidence_of_this_attempt_reads(vdir, attempt, root: Path) -> None:
    (root / "exit").write_text(lo.evidence_line(attempt, "0"), encoding="utf-8")
    got = lo.read_evidence(vdir, "exit", attempt)
    assert got.state is Probe.PRESENT and got.value == "0"
    assert lo.read_evidence(vdir, "missing", attempt).state is Probe.ABSENT


def test_a_previous_attempts_evidence_is_unknown(vdir, root: Path) -> None:
    # rv-7a3c #2: a retry's log and exit naming the PREVIOUS attempt
    earlier, now = lo.Attempt.new(42, 901), lo.Attempt.new(42, 901)
    (root / "exit").write_text(lo.evidence_line(earlier, "0"), encoding="utf-8")
    assert lo.read_evidence(vdir, "exit", now).state is Probe.UNKNOWN


@pytest.mark.parametrize(
    "text", ["0\n", "0", "", "{nonce} 0", "{nonce} 0\n1\n", "{nonce}\n", "{upper} 0\n"]
)
def test_evidence_without_this_attempts_nonce_is_unknown(
    vdir, attempt, root: Path, text
) -> None:
    body = text.format(nonce=attempt.nonce, upper=attempt.nonce.upper())
    (root / "exit").write_text(body, encoding="utf-8")
    assert lo.read_evidence(vdir, "exit", attempt).state is Probe.UNKNOWN


def test_an_attempt_nonce_is_strict() -> None:
    with pytest.raises(ValueError):
        lo.Attempt(42, 901, "short")
    with pytest.raises(ValueError):
        lo.Attempt(0, 901, "a" * 32)
    with pytest.raises(ValueError):
        lo.evidence_line(lo.Attempt.new(1, 1), "0\nforged")


@pytest.mark.parametrize("kind", ["symlink", "fifo", "badjson", "list", "badutf8"])
def test_an_invalid_record_is_unknown_and_never_overwritten(
    vdir, root: Path, tmp_path, kind
) -> None:
    # 7a-3a _bind fix (687794df8): invalid is not absent; it refuses and stays
    path = root / "binding.json"
    if kind == "symlink":
        (tmp_path / "t.json").write_text("{}", encoding="utf-8")
        path.symlink_to(tmp_path / "t.json")
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.write_bytes({"badjson": b"{", "list": b"[]", "badutf8": b"\xff"}[kind])
    before = os.lstat(path)
    assert lo.read_record(vdir, "binding.json").state is Probe.UNKNOWN
    assert lo.write_record(vdir, "binding.json", {"tree": "/t"}) is False
    after = os.lstat(path)
    assert (after.st_ino, after.st_mode, after.st_size) == (
        before.st_ino,
        before.st_mode,
        before.st_size,
    )
    # nothing written beside it but (round 6+) its writers' empty lock sidecar
    assert sorted(p.name for p in root.iterdir() if p.name != ".lock.binding.json") == [
        "binding.json"
    ]


def test_an_absent_record_is_absent_and_can_be_written(vdir) -> None:
    assert lo.read_record(vdir, "binding.json").state is Probe.ABSENT
    assert lo.write_record(vdir, "binding.json", {"tree": "/t"})
    got = lo.read_record(vdir, "binding.json")
    assert got.state is Probe.PRESENT and got.value == {"tree": "/t"}


# ---------------------------------------------- 5. executables and env


def _stub(dirpath: Path, name: str, body: str) -> Path:
    dirpath.mkdir(parents=True, exist_ok=True)
    dirpath.chmod(0o755)
    exe = dirpath / name
    exe.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    exe.chmod(0o755)
    return exe


def test_path_with_a_candidate_dir_first_still_runs_the_pinned_git(
    tmp_path: Path, monkeypatch
) -> None:
    # rv-7a3d #2 / rv-7a3b #5: executables came from PATH at call time
    base = tmp_path.resolve()
    marks = base / "marks"
    marks.mkdir()
    _stub(base / "trusted", "git", f'echo pinned >> "{marks}/ran"\necho "$@"\n')
    _stub(base / "cand", "git", f'echo candidate >> "{marks}/ran"\n')
    pins = lo.pin_executables(
        ["git"],
        [str(base / "trusted")],
        owners={os.getuid()},
        candidate_uid=os.getuid() + 4242,
    )
    monkeypatch.setenv("PATH", f"{base / 'cand'}{os.pathsep}{os.environ['PATH']}")
    env = lo.child_env(pins)
    env["PATH"] = (
        f"{base / 'cand'}{os.pathsep}{env['PATH']}"  # even in the child's PATH
    )
    res = lo.PinnedGit(pins["git"], env).run("/g", ["status"], 10)
    assert res.rc == 0 and "--git-dir=/g status" in res.out
    assert (marks / "ran").read_text(encoding="utf-8") == "pinned\n"


def test_path_with_a_candidate_dir_first_still_runs_the_pinned_docker(
    tmp_path: Path,
) -> None:
    base = tmp_path.resolve()
    marks = base / "marks"
    marks.mkdir()
    _stub(base / "trusted", "docker", f'echo "$@" >> "{marks}/ran"\necho n1\n')
    _stub(base / "cand", "docker", f'echo candidate >> "{marks}/ran"\n')
    pins = lo.pin_executables(["docker"], [str(base / "trusted")], owners={os.getuid()})
    env = lo.child_env(pins, set_={"DOCKER_HOST": ENDPOINT})
    env["PATH"] = f"{base / 'cand'}{os.pathsep}{env['PATH']}"
    docker = lo.PinnedDocker(pins["docker"], env, ENDPOINT)
    assert docker.ls("network", ["label=x=y"]) == ["n1"]
    assert (marks / "ran").read_text(
        encoding="utf-8"
    ) == "network ls -q --no-trunc --filter label=x=y\n"


def test_a_docker_port_with_a_context_or_another_host_never_runs(
    tmp_path: Path,
) -> None:
    base = tmp_path.resolve()
    marks = base / "marks"
    marks.mkdir()
    _stub(base / "trusted", "docker", f'echo ran >> "{marks}/ran"\necho c1\n')
    pins = lo.pin_executables(["docker"], [str(base / "trusted")], owners={os.getuid()})
    att = lo.Attempt.new(1, 2)
    for extra in (
        {"DOCKER_HOST": ENDPOINT, "DOCKER_CONTEXT": "colima"},
        {"DOCKER_HOST": "tcp://x:2375"},
        {},
    ):
        docker = lo.PinnedDocker(
            pins["docker"], lo.child_env(pins, set_=extra), ENDPOINT
        )
        assert (
            lo.docker_has(docker, "container", "c1", att, endpoint=ENDPOINT)
            is Probe.UNKNOWN
        )
        assert (
            lo.compose_project(docker, "land-td1", endpoint=ENDPOINT) is Probe.UNKNOWN
        )
        assert docker.rm("container", "c1") is False
    assert not (marks / "ran").exists()


def test_a_hung_docker_is_unknown(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path.resolve()
    _stub(base / "trusted", "docker", "exec sleep 30\n")
    pins = lo.pin_executables(["docker"], [str(base / "trusted")], owners={os.getuid()})
    monkeypatch.setattr(lo, "DOCKER_SECONDS", 0.5)
    docker = lo.PinnedDocker(
        pins["docker"], lo.child_env(pins, set_={"DOCKER_HOST": ENDPOINT}), ENDPOINT
    )
    assert lo.compose_project(docker, "land-td1", endpoint=ENDPOINT) is Probe.UNKNOWN


def test_pinning_refuses_a_writable_or_candidate_owned_tool(
    tmp_path: Path, monkeypatch
) -> None:
    base = tmp_path.resolve()
    exe = _stub(base / "loose", "git", "exit 0\n")
    exe.chmod(0o777)
    with pytest.raises(lo.Unpinned):
        lo.pin_executables(["git"], [str(base / "loose")], owners={os.getuid()})
    exe.chmod(0o755)
    (base / "loose").chmod(0o777)
    with pytest.raises(lo.Unpinned):
        lo.pin_executables(["git"], [str(base / "loose")], owners={os.getuid()})
    (base / "loose").chmod(0o755)
    # the candidate's own account owns it
    with pytest.raises(lo.Unpinned):
        lo.pin_executables(
            ["git"],
            [str(base / "loose")],
            owners={os.getuid()},
            candidate_uid=os.getuid(),
        )
    # a trusted-looking name that resolves into a writable directory
    writable = base / "drop"
    writable.mkdir()
    writable.chmod(0o777)
    real = writable / "git-real"
    real.write_text("#!/bin/sh\n", encoding="utf-8")
    real.chmod(0o755)
    _stub(base / "bin", "placeholder", "")
    (base / "bin" / "git").symlink_to(real)
    with pytest.raises(lo.Unpinned):
        lo.pin_executables(["git"], [str(base / "bin")], owners={os.getuid()})
    # PATH is never consulted
    monkeypatch.setenv("PATH", str(base / "loose"))
    with pytest.raises(lo.Unpinned):
        lo.pin_executables(["git"], [], owners={os.getuid()})


def test_the_child_environment_is_an_allow_list(tmp_path: Path) -> None:
    # rv-7a3d #3: a deny-list environment passed CC to uv sync
    base = tmp_path.resolve()
    _stub(base / "trusted", "git", "exit 0\n")
    pins = lo.pin_executables(["git"], [str(base / "trusted")], owners={os.getuid()})
    ambient = {
        "CC": "/tmp/evil-cc",
        "CXX": "/tmp/evil-cxx",
        "LD_PRELOAD": "/tmp/evil.so",
        "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
        "GIT_SSH_COMMAND": "evil",
        "GIT_DIR": "/elsewhere",
        "PYTHONPATH": "/tmp/evil",
        "DOCKER_CONTEXT": "other",
        "PATH": "/tmp/cand:/usr/bin",
        "LANG": "en_IE.UTF-8",
    }
    env = lo.child_env(
        pins, ["LANG", "TZ"], set_={"DOCKER_HOST": ENDPOINT}, base=ambient
    )
    assert env == {
        "LANG": "en_IE.UTF-8",
        "DOCKER_HOST": ENDPOINT,
        "PATH": str(base / "trusted"),
    }
    for bad in ("PATH", "path", "Path", "A-B", "", "1X", "http proxy"):
        with pytest.raises(ValueError):
            lo.child_env(pins, [bad], base=ambient)
    for setter in ({"PATH": "/tmp/cand"}, {"path": "/tmp/cand"}):
        with pytest.raises(ValueError):
            lo.child_env(pins, set_=setter)


def test_a_lowercase_name_passes_only_when_named_exactly(tmp_path: Path) -> None:
    # 7a-3d adoption: fleet-wave's LANDER_ENV_KEEP keeps lowercase proxies
    base = tmp_path.resolve()
    _stub(base / "trusted", "git", "exit 0\n")
    pins = lo.pin_executables(["git"], [str(base / "trusted")], owners={os.getuid()})
    ambient = {
        "http_proxy": "http://proxy.invalid:3128",
        "HTTP_PROXY": "http://other.invalid:3128",
        "https_proxy": "http://proxy.invalid:3128",
        "no_proxy": "localhost",
        "NO_PROXY": "evil",
    }
    env = lo.child_env(pins, ["http_proxy", "no_proxy"], base=ambient)
    assert env == {
        "http_proxy": "http://proxy.invalid:3128",
        "no_proxy": "localhost",
        "PATH": str(base / "trusted"),
    }
    upper = lo.child_env(pins, ["HTTP_PROXY"], base=ambient)
    assert (
        "http_proxy" not in upper and upper["HTTP_PROXY"] == "http://other.invalid:3128"
    )


# ------------------------------------------- real local git (tmp only)


@pytest.fixture
def real_git(tmp_path: Path) -> lo.PinnedGit:
    try:
        pins = lo.pin_executables(["git"])
    except lo.Unpinned:
        pytest.skip("no trusted git on this host")
    home = tmp_path / "home"
    home.mkdir()
    env = lo.child_env(
        pins,
        set_={
            "HOME": str(home),
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        },
    )
    return lo.PinnedGit(pins["git"], land_git.harden_env(env))


def _commit(git: lo.PinnedGit, gd: str, msg: str) -> str:
    tree = git.run(gd, ["hash-object", "-t", "tree", "-w", "--stdin"], 10)
    assert tree.rc == 0, tree
    res = git.run(gd, ["commit-tree", tree.out.strip(), "-m", msg], 10)
    assert res.rc == 0, res
    return res.out.strip()


def test_real_git_create_only_and_compare_and_delete(
    real_git, journal, tmp_path: Path
) -> None:
    gd = str(tmp_path.resolve() / "hub.git")
    assert real_git.run(gd, ["init", "--bare", "-q", gd], 10).rc == 0
    a, b = _commit(real_git, gd, "a"), _commit(real_git, gd, "b")
    assert real_git.run(gd, ["update-ref", "refs/heads/taken", a], 10).rc == 0
    assert lo.create_ref(journal, real_git, gd, "refs/heads/taken", b) is None
    assert lo.ref_state(real_git, gd, "refs/heads/taken").value == a
    owned = lo.create_ref(journal, real_git, gd, "refs/heads/ours", a)
    assert owned is not None
    assert real_git.run(gd, ["update-ref", "refs/heads/ours", b], 10).rc == 0
    assert lo.delete_git_ref(journal, real_git, owned) is Removal.REFUSED
    assert lo.ref_state(real_git, gd, "refs/heads/ours").value == b
    assert real_git.run(gd, ["update-ref", "refs/heads/ours", a], 10).rc == 0
    assert lo.delete_git_ref(journal, real_git, owned) is Removal.REMOVED
    assert lo.ref_state(real_git, gd, "refs/heads/ours").state is Probe.ABSENT


def test_real_git_fetch_writes_no_ref(real_git, tmp_path: Path) -> None:
    # FLEET (a)/(c): a fetch that writes ONLY FETCH_HEAD, even with a
    # configured remote whose refspec would update a tracking ref
    base = tmp_path.resolve()
    src, dst = str(base / "src.git"), str(base / "dst.git")
    for gd in (src, dst):
        assert real_git.run(gd, ["init", "--bare", "-q", gd], 10).rc == 0
    tip = _commit(real_git, src, "tip")
    assert real_git.run(src, ["update-ref", "refs/heads/main", tip], 10).rc == 0
    assert real_git.run(dst, ["remote", "add", "origin", src], 10).rc == 0
    got = lo.fetch_commit(real_git, dst, "origin", "refs/heads/main", expect=tip)
    assert got.state is Probe.PRESENT and got.value == tip
    refs = real_git.run(dst, ["for-each-ref", "--format=%(refname)"], 10)
    assert refs.rc == 0 and refs.out.strip() == ""
    wrong = lo.fetch_commit(real_git, dst, "origin", "refs/heads/main", expect="c" * 40)
    assert wrong.state is Probe.UNKNOWN


# ------------------- named regressions from rva-land-boundary-7a3b-1610


def test_stack_absent_fails_closed_when_ps_lists_and_inspect_would_fail() -> None:
    # rva-7a3b-1610 #1: _stack_absent saw [] after `ps` listed c1,c2 and the
    # inspect failed. The primitive never inspects: a non-empty
    # label-filtered listing IS present; a failed listing is unknown; an
    # empty project name refuses.
    project = "precis-test-slice-pr-73"
    docker = FakeDocker()
    for ident in ("c1", "c2"):
        docker.objects["container"][ident] = {lo.COMPOSE_PROJECT_LABEL: project}
    assert lo.compose_project(docker, project, endpoint=ENDPOINT) is Probe.PRESENT
    docker.broken.add("container")
    assert lo.compose_project(docker, project, endpoint=ENDPOINT) is Probe.UNKNOWN
    docker.broken = {"volume"}
    docker.objects["container"].clear()
    assert lo.compose_project(docker, project, endpoint=ENDPOINT) is Probe.UNKNOWN
    with pytest.raises(ValueError):
        lo.compose_project(docker, "", endpoint=ENDPOINT)


def test_an_unforced_refspec_is_not_create_only_but_the_primitive_is(
    real_git, journal, tmp_path: Path
) -> None:
    # rva-7a3b-1610 #2: fetch_pr_head's force=False fallback
    # (`pull/<n>/head:refs/heads/<b>`, no `+`) fast-forwards a branch that
    # already exists. A ref-less fetch, then update-ref with a zero old
    # value, leaves it alone and journals nothing.
    base = tmp_path.resolve()
    src = str(base / "origin.git")
    assert real_git.run(src, ["init", "--bare", "-q", src], 10).rc == 0
    old = _commit(real_git, src, "old")
    tree = real_git.run(src, ["rev-parse", f"{old}^{{tree}}"], 10).out.strip()
    new = real_git.run(src, ["commit-tree", tree, "-p", old, "-m", "new"], 10)
    assert new.rc == 0
    new_sha = new.out.strip()
    assert real_git.run(src, ["update-ref", "refs/heads/base", old], 10).rc == 0
    assert real_git.run(src, ["update-ref", "refs/pull/73/head", new_sha], 10).rc == 0
    branch = "refs/heads/slice/pr-73"
    hubs = {}
    for name in ("git-says", "primitive"):
        gd = str(base / f"{name}.git")
        assert real_git.run(gd, ["init", "--bare", "-q", gd], 10).rc == 0
        assert real_git.run(gd, ["remote", "add", "origin", src], 10).rc == 0
        got = lo.fetch_commit(real_git, gd, "origin", "refs/heads/base", expect=old)
        assert got.state is Probe.PRESENT
        # a concurrent creator made the branch, at an ancestor of the PR head
        assert real_git.run(gd, ["update-ref", branch, old], 10).rc == 0
        hubs[name] = gd
    # git itself: the unforced refspec MOVES the existing branch
    unforced = real_git.run(
        hubs["git-says"], ["fetch", "-q", "origin", f"refs/pull/73/head:{branch}"], 10
    )
    assert unforced.rc == 0
    assert lo.ref_state(real_git, hubs["git-says"], branch).value == new_sha
    # the primitive: the fetch writes no ref; create-only refuses the branch
    gd = hubs["primitive"]
    got = lo.fetch_commit(real_git, gd, "origin", "refs/pull/73/head", expect=new_sha)
    assert got.state is Probe.PRESENT and got.value == new_sha
    assert lo.create_ref(journal, real_git, gd, branch, new_sha) is None
    assert lo.ref_state(real_git, gd, branch).value == old
    assert _held(journal) == []


# ------------- ratchet: no by-name delete through the ports (FLEET a+b)
#
# The ports' raw deletes are the primitive's to call, after the journal
# and identity checks: ``DockerPort.rm`` and a deleting verb through
# ``GitPort.run``/``PinnedGit.run``. Anywhere else in src/ they would be a
# delete by NAME, so this AST scan fails on:
#   * any attribute named ``rm`` (a call ``x.rm(...)`` or a reference
#     ``f = x.rm``) — today only the docker port has one;
#   * a port-shaped ``.run(git_dir, args, timeout)`` call (two or more
#     positional arguments) whose ``args`` is a literal list/tuple naming
#     a deleting git verb;
#   * in a module that imports ``land_owned``, a port-shaped ``.run`` whose
#     ``args`` is not a literal (it cannot be checked, so it counts).
# Allow-listed: src/precis/workers/land_owned.py itself, nothing else.

_SRC = Path(__file__).resolve().parent.parent / "src"
_ALLOWED = {"precis/workers/land_owned.py"}


def _short_flags(toks: list[str]) -> set[str]:
    """Every single-letter flag, combined ones split (``-Df`` → D, f)."""
    out: set[str] = set()
    for t in toks:
        if t.startswith("-") and not t.startswith("--") and len(t) > 1:
            out.update(t[1:])
    return out


def _deleting(toks: list[str]) -> bool:
    has = set(toks).__contains__
    short = _short_flags(toks)
    if has("update-ref") and ("d" in short or has("--delete") or has("--stdin")):
        return True
    if (has("branch") or has("tag")) and (
        "d" in short or "D" in short or has("--delete")
    ):
        return True
    if has("symbolic-ref") and ("d" in short or has("--delete")):
        return True
    if has("worktree") and (has("remove") or has("prune")):
        return True
    if has("fetch") and (
        "p" in short or "P" in short or has("--prune") or has("--prune-tags")
    ):
        return True
    if has("push") and (
        has("--delete")
        or "d" in short
        or has("--mirror")
        or has("--prune")
        or any(t.startswith((":", "+:")) for t in toks)
    ):
        return True
    return has("remote") and (has("remove") or has("rm") or has("prune"))


#: Git verbs that delete with some flag (see :func:`_deleting`).
_DELETE_CAPABLE = frozenset(
    {
        "update-ref",
        "branch",
        "tag",
        "symbolic-ref",
        "worktree",
        "fetch",
        "push",
        "remote",
    }
)


def _lead(node: ast.expr) -> str | None:
    """The literal text an argv element starts with: a string constant,
    the left side of ``'…' + x``, or an f-string's leading text."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _lead(node.left)
    if isinstance(node, ast.JoinedStr) and node.values:
        return _lead(node.values[0])
    return None


def _port_args(node: ast.Call) -> ast.expr | None:
    """The ``args`` of a port-shaped ``.run(git_dir, args, timeout)`` call:
    the second positional argument, or ``args=`` when a ``git_dir`` is
    given (positionally or by keyword) — so ``subprocess.run(args=…)``
    is not taken for a port call."""
    kw = {k.arg: k.value for k in node.keywords if k.arg}
    if len(node.args) >= 2:
        return node.args[1]
    if "args" in kw and (len(node.args) == 1 or "git_dir" in kw):
        return kw["args"]
    return None


def _port_delete_sites(tree: ast.AST, imports_primitive: bool) -> list[str]:
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "rm":
            hits.append(f"{node.lineno}: .rm")
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "run"
        ):
            continue
        args = _port_args(node)
        if args is None:
            continue
        if isinstance(args, (ast.List, ast.Tuple)):
            leads = [_lead(e) for e in args.elts]
            toks = [t for t in leads if t is not None]
            if _deleting(toks):
                hits.append(f"{node.lineno}: .run deleting {toks}")
            elif imports_primitive and (
                any(isinstance(e, ast.Starred) for e in args.elts)
                or not args.elts
                or leads[0] is None
            ):
                hits.append(f"{node.lineno}: .run with a dynamic verb or starred args")
            elif (
                imports_primitive
                and leads[0] in _DELETE_CAPABLE
                and any(lead is None for lead in leads[1:])
            ):
                # Gemini 77cf53602 #5: a variable after a deleting-capable
                # verb may be `-d`; it cannot be checked, so it counts
                hits.append(f"{node.lineno}: .run {leads[0]} with a dynamic argument")
        elif imports_primitive:
            hits.append(f"{node.lineno}: .run with unresolvable args")
    return hits


def _imports_primitive(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod.endswith("land_owned") or any(
                a.name == "land_owned" for a in node.names
            ):
                return True
        if isinstance(node, ast.Import) and any(
            a.name.endswith("land_owned") for a in node.names
        ):
            return True
    return False


def test_ratchet_no_port_delete_outside_the_primitive() -> None:
    offenders: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC).as_posix()
        if rel in _ALLOWED:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders += [
            f"src/{rel}:{h}" for h in _port_delete_sites(tree, _imports_primitive(tree))
        ]
    assert offenders == [], (
        "a docker rm or deleting git verb through a port outside land_owned is a "
        "delete by NAME: use remove_docker / delete_git_ref / remove_path on a journal "
        "entry (or add the operation to land_owned, with its test):\n"
        + "\n".join(offenders)
    )


def test_ratchet_scanner_sees_the_primitives_own_deletes() -> None:
    # positive control: the allow-listed module's real delete sites are found
    path = _SRC / "precis" / "workers" / "land_owned.py"
    hits = _port_delete_sites(ast.parse(path.read_text(encoding="utf-8")), True)
    assert any(".rm" in h for h in hits)
    assert sum("update-ref" in h for h in hits) >= 2  # create_ref undo + delete_git_ref


@pytest.mark.parametrize(
    "src",
    [
        "docker.rm('container', cid)",
        "f = port.rm",
        "git.run(gd, ['update-ref', '-d', ref, sha], 30)",
        "git.run(gd, ['update-ref', '--stdin'], 30)",
        "git.run(gd, ['branch', '-D', name], 30)",
        "git.run(gd, ['tag', '--delete', name], 30)",
        "git.run(gd, ['worktree', 'remove', '--force', tree], 30)",
        "git.run(gd, ('push', 'origin', '--delete', b), 30)",
        "git.run(gd, ['push', 'origin', ':' + b], 30)",
        "git.run(gd, ['push', 'origin', ':refs/heads/x'], 30)",
        "git.run(gd, ['push', 'origin', f':refs/heads/{b}'], 30)",
        "git.run(gd, ['symbolic-ref', '-d', 'HEAD'], 30)",
    ],
)
def test_ratchet_flags_a_by_name_delete(src: str) -> None:
    assert _port_delete_sites(ast.parse(src), False)


@pytest.mark.parametrize(
    "src,imports",
    [
        ("git.run(gd, ['for-each-ref', ref], 30)", True),
        # round 6 (Gemini #5): where the primitive is imported a dynamic
        # argument after a delete-capable verb counts; elsewhere it passes
        ("git.run(gd, ['branch', name, sha], 30)", False),
        ("git.run(gd, ['rev-parse', name], 30)", True),
        ("subprocess.run(['git', 'branch', '-D', b], timeout=5)", False),
        ("git.run(gd, args, 30)", False),
    ],
)
def test_ratchet_passes_reads_and_creates(src: str, imports: bool) -> None:
    assert _port_delete_sites(ast.parse(src), imports) == []


def test_ratchet_counts_an_unresolvable_port_call_where_the_primitive_is_imported() -> (
    None
):
    tree = ast.parse("from precis.workers import land_owned\ngit.run(gd, args, 30)\n")
    assert _imports_primitive(tree)
    assert _port_delete_sites(tree, _imports_primitive(tree))


# ===================== additions ruled by the coordinator (7a-3p round 3)

# ---------------------------------------- the trust rule (CONSOLE's hosts)

WORKER = 4242
OTHER = 777


class HostShape:
    """Fakes uid/mode per directory (by inode) through ``lo._fstat``; every
    ancestor of the test tree reads as root-owned 0755, so the whole path
    from ``/`` is the host shape under test."""

    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.over: dict[tuple[int, int], tuple[int, int]] = {}
        for anc in [base, *base.parents]:
            self.set(anc, 0, 0o755)
        real = os.fstat
        real_l = os.lstat

        def shaped(st: os.stat_result) -> os.stat_result:
            got = self.over.get((st.st_dev, st.st_ino))
            if got is None:
                return st
            uid, mode = got
            kind = stat.S_IFMT(st.st_mode)
            return os.stat_result(
                (kind | mode, st.st_ino, st.st_dev, st.st_nlink, uid, st.st_gid,
                 st.st_size, int(st.st_atime), int(st.st_mtime), int(st.st_ctime))
            )  # fmt: skip

        def fake(fd: int) -> os.stat_result:
            return shaped(real(fd))

        def fake_l(path: str) -> os.stat_result:
            return shaped(real_l(path))

        monkeypatch.setattr(lo, "_fstat", fake)
        monkeypatch.setattr(lo, "_lstat", fake_l, raising=False)

    def set(self, path: Path, uid: int, mode: int) -> Path:
        st = os.lstat(path)
        self.over[(st.st_dev, st.st_ino)] = (uid, mode)
        return path

    def mkdir(self, path: Path, uid: int, mode: int) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        return self.set(path, uid, mode)


def _trusted(path: Path) -> Found[lo.VerifiedDir]:
    got = lo.VerifiedDir.open_root(str(path), uid=WORKER)
    if got.value is not None:
        got.value.close()
    return got


def test_host_linux_root_sticky_ops_root_with_worker_run_dirs_is_trusted(
    tmp_path: Path, monkeypatch
) -> None:
    # a Linux builder: /tmp root 1777, ops root root:root 1777, run dirs worker 755
    base = tmp_path.resolve()
    host = HostShape(base, monkeypatch)
    tmp = host.mkdir(base / "tmp", 0, 0o1777)
    ops = host.mkdir(tmp / "precis-slice-ops", 0, 0o1777)
    host.mkdir(ops / "td42", WORKER, 0o755)
    assert _trusted(ops).state is Probe.PRESENT
    got = lo.VerifiedDir.open_root(str(ops), uid=WORKER)
    assert got.value is not None
    with got.value as root:
        assert root.open_dir("td42").state is Probe.PRESENT


def test_host_linux_worker_owned_ops_root_is_trusted(
    tmp_path: Path, monkeypatch
) -> None:
    # a Linux builder with a worker-owned ops root: /tmp root 1777, ops root worker 755
    base = tmp_path.resolve()
    host = HostShape(base, monkeypatch)
    tmp = host.mkdir(base / "tmp", 0, 0o1777)
    ops = host.mkdir(tmp / "precis-slice-ops", WORKER, 0o755)
    assert _trusted(ops).state is Probe.PRESENT


def test_host_mac_private_tmpdir_with_var_symlink_resolved_at_start(
    tmp_path: Path, monkeypatch
) -> None:
    # a Mac worker: /var -> private/var, $TMPDIR worker-owned 0700
    base = tmp_path.resolve()
    host = HostShape(base, monkeypatch)
    private = host.mkdir(base / "private", 0, 0o755)
    folders = host.mkdir(private / "var" / "folders", 0, 0o755)
    host.set(private / "var", 0, 0o755)
    xx = host.mkdir(folders / "xx", 0, 0o755)
    ident = host.mkdir(xx / "worker-id", WORKER, 0o755)
    tmpdir = host.mkdir(ident / "T", WORKER, 0o700)
    host.mkdir(tmpdir / "precis-slice-ops", WORKER, 0o755)
    (base / "var").symlink_to(private / "var")
    host.set(base / "var", 0, 0o755)  # the platform alias: root's, in a root dir
    configured = str(
        base / "var" / "folders" / "xx" / "worker-id" / "T" / "precis-slice-ops"
    )
    # the configured spelling has a symlink: refused as walked ...
    assert _trusted(Path(configured)).state is Probe.UNKNOWN
    # ... resolved ONCE at start, the canonical spelling is trusted
    canonical = lo.canonical_root(configured)
    assert canonical.value == str(tmpdir / "precis-slice-ops")
    assert _trusted(Path(canonical.value)).state is Probe.PRESENT


@pytest.mark.parametrize("owner", [WORKER, OTHER])
def test_a_symlinked_ops_root_name_under_a_sticky_dir_is_refused(
    tmp_path: Path, monkeypatch, owner: int
) -> None:
    # codex 67438484b #5: realpath before the walk let a link at the ops-root
    # name in a sticky /tmp redirect it to another, trusted-looking dir
    base = tmp_path.resolve()
    host = HostShape(base, monkeypatch)
    tmp = host.mkdir(base / "tmp", 0, 0o1777)
    decoy = host.mkdir(tmp / "decoy", WORKER, 0o755)
    link = tmp / "precis-slice-ops"
    link.symlink_to(decoy)
    host.set(link, owner, 0o777)
    # behaviour first (any API): the configured spelling is NOT trusted —
    # before the fix, check_root resolved it to the decoy and said trusted
    ok, lines = lo.check_root(str(link), uid=WORKER)
    assert not ok and any(str(link) in line for line in lines)
    assert not any(line == "verdict: trusted" for line in lines)
    got = lo.canonical_root(str(link))
    assert got.state is Probe.UNKNOWN and str(link) in got.why
    assert _trusted(link).state is Probe.UNKNOWN


def test_a_root_owned_link_in_a_writable_dir_is_refused(
    tmp_path: Path, monkeypatch
) -> None:
    base = tmp_path.resolve()
    host = HostShape(base, monkeypatch)
    tmp = host.mkdir(base / "tmp", 0, 0o1777)
    decoy = host.mkdir(tmp / "decoy", WORKER, 0o755)
    link = tmp / "precis-slice-ops"
    link.symlink_to(decoy)
    host.set(link, 0, 0o777)  # root's link, but in a sticky writable dir
    ok, lines = lo.check_root(str(link), uid=WORKER)
    assert not ok and "verdict: trusted" not in lines
    assert lo.canonical_root(str(link)).state is Probe.UNKNOWN


def test_host_a_squatted_fixed_name_is_unknown(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path.resolve()
    host = HostShape(base, monkeypatch)
    ops = host.mkdir(base / "tmp" / "precis-slice-ops", 0, 0o1777)
    host.set(base / "tmp", 0, 0o1777)
    host.mkdir(ops / "land-bindings", OTHER, 0o755)
    host.mkdir(ops / "uv-cache", WORKER, 0o777)
    got = lo.VerifiedDir.open_root(str(ops), uid=WORKER)
    assert got.value is not None
    with got.value as root:
        assert root.open_dir("land-bindings").state is Probe.UNKNOWN
        assert root.open_dir("uv-cache").state is Probe.UNKNOWN


@pytest.mark.parametrize(
    "uid,mode",
    [(0, 0o775), (0, 0o777), (WORKER, 0o1777), (OTHER, 0o755), (OTHER, 0o1777)],
)
def test_host_a_non_sticky_writable_or_foreign_component_is_refused(
    tmp_path: Path, monkeypatch, uid: int, mode: int
) -> None:
    base = tmp_path.resolve()
    host = HostShape(base, monkeypatch)
    shared = host.mkdir(base / "shared", uid, mode)
    ops = host.mkdir(shared / "precis-slice-ops", WORKER, 0o755)
    got = _trusted(ops)
    assert got.state is Probe.UNKNOWN
    assert got.why.startswith(str(shared) + ":")


@pytest.mark.parametrize("mode", [0o755, 0o700, 0o1777])
def test_host_a_third_account_below_a_root_sticky_dir_is_refused(
    tmp_path: Path, monkeypatch, mode: int
) -> None:
    # accepted rule 3: below a root-owned sticky writable dir the next
    # component is the worker's or root's — a THIRD account's is refused,
    # as the ops root itself and as an intermediate directory
    base = tmp_path.resolve()
    host = HostShape(base, monkeypatch)
    tmp = host.mkdir(base / "tmp", 0, 0o1777)
    squat = host.mkdir(tmp / "precis-slice-ops", OTHER, mode)
    got = _trusted(squat)
    assert got.state is Probe.UNKNOWN
    assert got.why.startswith(str(squat) + ":") and f"uid {OTHER}" in got.why
    host.mkdir(squat / "inner", WORKER, 0o755)
    deeper = _trusted(squat / "inner")
    assert deeper.state is Probe.UNKNOWN
    assert deeper.why.startswith(str(squat) + ":")
    # the same shape with the worker's or root's directory is trusted
    for uid in (WORKER, 0):
        host.set(squat, uid, 0o755)
        assert _trusted(squat).state is Probe.PRESENT


def test_check_root_cli_prints_the_verdict(root: Path, capsys) -> None:
    (root / "td42").mkdir()
    (root / "shared").mkdir()
    (root / "shared").chmod(0o777)
    assert lo.main(["--check-root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "verdict: trusted" in out
    assert "child td42: ok" in out
    assert "child shared: refused" in out
    root.chmod(0o777)
    try:
        assert lo.main(["--check-root", str(root)]) == 1
        assert "verdict: refused: " + str(root) in capsys.readouterr().out
    finally:
        root.chmod(0o700)
    assert lo.main(["--check-root", str(root / "missing")]) == 1


# ------------------------------------------------- (A) open_parent


def test_open_parent_gives_the_verified_dir_and_leaf(root: Path) -> None:
    (root / "td42" / "abc").mkdir(parents=True)
    got = lo.open_parent(str(root), f"{root}/td42/abc/exit")
    assert got.state is Probe.PRESENT and got.value is not None
    d, leaf = got.value
    with d:
        assert leaf == "exit"
        assert (d.dev, d.ino) == (
            os.stat(root / "td42" / "abc").st_dev,
            os.stat(root / "td42" / "abc").st_ino,
        )


@pytest.mark.parametrize(
    "rel", ["td42/../td43/exit", "td42/./exit", "td42//exit", "", "td42/link/exit"]
)
def test_open_parent_refuses_dotdot_empty_and_links(
    root: Path, tmp_path: Path, rel
) -> None:
    (root / "td42").mkdir()
    (root / "td43").mkdir()
    (root / "td42" / "link").symlink_to(tmp_path)
    assert lo.open_parent(str(root), f"{root}/{rel}").state is Probe.UNKNOWN


def test_open_parent_takes_an_alias_only_if_it_resolves_to_the_root(
    tmp_path: Path, monkeypatch
) -> None:
    # Gemini 77cf53602 #3: an alias is resolved by the ROOT rule (a root-owned
    # link in a root-only dir: /var -> /private/var), never a blind realpath
    base = tmp_path.resolve()
    host = HostShape(base, monkeypatch)
    root = host.mkdir(base / "ops", WORKER, 0o700)
    host.mkdir(root / "td42", WORKER, 0o700)
    alias = base / "alias"
    alias.symlink_to(root)
    host.set(alias, 0, 0o755)  # root's link, in a root-only dir
    mine = base / "mine"
    mine.symlink_to(root)
    host.set(mine, WORKER, 0o755)  # a link the worker (or anyone) made
    other = host.mkdir(base / "other", WORKER, 0o700)
    got = lo.open_parent(
        str(root), f"{alias}/td42/exit", aliases=[str(alias)], uid=WORKER
    )
    assert got.state is Probe.PRESENT and got.value is not None
    got.value[0].close()
    for spelling, aliases in (
        (f"{alias}/td42/exit", []),
        (f"{mine}/td42/exit", [str(mine)]),
        (f"{other}/td42/exit", [str(other)]),
        ("/etc/passwd", []),
    ):
        assert (
            lo.open_parent(str(root), spelling, aliases=aliases, uid=WORKER).state
            is Probe.UNKNOWN
        ), spelling


# ---------------------------------------------- (B) attempt run dirs


def test_an_attempt_run_dir_is_named_by_its_nonce(
    vdir, journal, root: Path, attempt
) -> None:
    (root / "td42").mkdir()
    parent = vdir.open_dir("td42").value
    assert parent is not None
    with parent:
        made = lo._make_attempt_dir(journal, parent)
        assert made.state is Probe.PRESENT and made.value is not None
        with made.value as run:
            assert run.path.endswith("/" + attempt.nonce)
            assert stat.S_IMODE(os.stat(root / "td42" / attempt.nonce).st_mode) == 0o700
            again = lo.open_attempt(str(root), "td42", attempt)
            assert again.value is not None
            with again.value as same:
                assert (same.dev, same.ino) == (run.dev, run.ino)
        # a second create for the same attempt never adopts the existing dir
        assert lo._make_attempt_dir(journal, parent).state is Probe.UNKNOWN
    other = lo.Attempt.new(42, 901)
    assert lo.open_attempt(str(root), "td42", other).state is Probe.ABSENT


def test_a_preexisting_nonce_dir_is_not_adopted(
    vdir, journal, root: Path, attempt
) -> None:
    (root / "td42" / attempt.nonce).mkdir(parents=True)
    parent = vdir.open_dir("td42").value
    assert parent is not None
    with parent:
        assert lo._make_attempt_dir(journal, parent).state is Probe.UNKNOWN
    assert _held(journal) == []


# ------------------------------------------------ (5) attempt in job meta


class FakeCtx:
    """Behaves like the real ``DispatchContext``: ``self.db`` is the
    committed job record (it starts as the claim-time snapshot); writes
    (``cas_meta``, and ``set_meta`` for an old-head run) go there and do
    NOT refresh the ``meta`` snapshot; ``meta_now`` re-reads ``db``.
    ``ref_id`` is the job; ``meta.params.todo_id`` the todo."""

    def __init__(
        self, meta: dict | None = None, *, job: int = 901, todo: int = 42
    ) -> None:
        self.meta: dict = {"params": {"todo_id": todo}, **(meta or {})}
        self.ref_id = job
        self.db: dict = json.loads(json.dumps(self.meta))
        self.writes: list[str] = []

    def set_meta(self, **kw: object) -> None:
        self.writes.extend(kw)
        self.db.update(kw)

    def cas_meta(self, key: str, expected: object, new: object) -> bool:
        have = json.dumps(self.db[key], sort_keys=True) if key in self.db else None
        want = None if expected is None else json.dumps(expected, sort_keys=True)
        if have != want:
            return False
        self.writes.append(key)
        self.db[key] = json.loads(json.dumps(new))
        return True

    def meta_now(self) -> dict:
        return json.loads(json.dumps(self.db))


@pytest.fixture(autouse=True)
def _fresh_attempt_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lo, "_PERSISTED", {}, raising=False)
    monkeypatch.setattr(lo, "_RUNS", {}, raising=False)


def _stale(ctx: FakeCtx, meta: dict | None = None) -> FakeCtx:
    """Another context of the SAME job (another worker, a resume): the same
    committed record, its own claim-time snapshot (default: ``ctx``'s)."""
    other = FakeCtx(job=ctx.ref_id)
    other.meta = json.loads(json.dumps(ctx.meta if meta is None else meta))
    other.db = ctx.db
    return other


def test_the_attempt_is_persisted_and_restored_from_job_meta() -> None:
    ctx = FakeCtx()
    assert lo.job_attempt(ctx, 42, 901).state is Probe.ABSENT
    started = lo.job_attempt(ctx, 42, 901, start=True)
    assert started.value is not None
    assert ctx.db[lo.ATTEMPT_META_KEY]["nonce"] == started.value.nonce
    assert ctx.writes == [lo.ATTEMPT_META_KEY]  # one compare-and-set
    restored = lo.job_attempt(ctx, 42, 901)
    assert restored.state is Probe.PRESENT and restored.value == started.value
    # another, stale snapshot of the same job reads the committed record
    assert lo.job_attempt(_stale(ctx), 42, 901).value == started.value
    # ruling (REUSE): a relaunch returns the persisted attempt, never a new one
    relaunch = lo.job_attempt(_stale(ctx), 42, 901, start=True)
    assert relaunch.value == started.value
    assert ctx.writes == [lo.ATTEMPT_META_KEY]


def test_land_owned_never_writes_job_meta_unconditionally() -> None:
    # FLEET (2): every owned key goes through cas_meta; no set_meta at all
    path = _SRC / "precis" / "workers" / "land_owned.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    hits = [
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute) and n.attr == "set_meta"
    ]
    assert hits == [], f"land_owned writes job meta with set_meta at {hits}"
    from precis.workers.executors._context import DispatchContext

    for name in ("cas_meta", "meta_now"):
        assert hasattr(lo.MetaPort, name) and hasattr(DispatchContext, name)


@pytest.mark.parametrize(
    "raw",
    [
        "x",
        None,
        {"todo_id": 42, "job_id": 901},
        {"todo_id": "42", "job_id": 901, "nonce": "a" * 32},
        {"todo_id": 42, "job_id": 901, "nonce": "short"},
        {"todo_id": 42, "job_id": 900, "nonce": "a" * 32},
        {"todo_id": True, "job_id": 901, "nonce": "a" * 32},
    ],
)
def test_a_malformed_or_foreign_persisted_attempt_is_unknown(raw) -> None:
    ctx = FakeCtx({lo.ATTEMPT_META_KEY: raw})
    assert lo.job_attempt(ctx, 42, 901).state is Probe.UNKNOWN


@pytest.mark.parametrize("job,todo", [(900, 42), (901, 43)])
def test_the_attempt_accessor_refuses_another_jobs_identity(
    job: int, todo: int
) -> None:
    # codex 67438484b #3: the ids are checked against the context's own
    ctx = FakeCtx(job=job, todo=todo)
    assert lo.job_attempt(ctx, 42, 901).state is Probe.UNKNOWN
    assert lo.job_attempt(ctx, 42, 901, start=True).state is Probe.UNKNOWN
    assert ctx.writes == []


# --------------------------------------------------- (3) compose claims


def test_compose_vacant_needs_the_nonce_and_an_empty_project(journal) -> None:
    docker = FakeDocker()
    project = f"precis-test-land-td42-{journal.attempt.nonce}"
    assert lo.compose_vacant(journal, docker, project) is True
    assert lo.compose_vacant(journal, docker, "precis-test-land-td42") is False
    assert (
        lo.compose_vacant(journal, docker, f"precis-test-land-td42-{'f' * 32}") is False
    )
    docker.objects["network"]["n1"] = {lo.COMPOSE_PROJECT_LABEL: project}
    assert lo.compose_vacant(journal, docker, project) is False
    docker.objects["network"].clear()
    docker.broken.add("volume")
    assert lo.compose_vacant(journal, docker, project) is False


def test_claim_compose_journals_the_listed_ids_and_release_rechecks_the_label(
    journal,
) -> None:
    docker = FakeDocker()
    project = f"precis-test-land-td42-{journal.attempt.nonce}"
    assert lo.compose_vacant(journal, docker, project) is True
    # ... compose up creates these:
    lab = {lo.COMPOSE_PROJECT_LABEL: project}
    docker.objects["container"].update({"c1": dict(lab), "c2": dict(lab)})
    docker.objects["network"]["n1"] = dict(lab)
    docker.objects["volume"]["v1"] = dict(lab)
    docker.objects["container"]["foreign"] = {lo.COMPOSE_PROJECT_LABEL: "other"}
    got = lo.claim_compose(journal, docker, project)
    assert got.state is Probe.PRESENT and got.value is not None
    assert sorted(o.ident for o in got.value) == ["c1", "c2", "n1", "v1"]
    # c2 was replaced by another object under that id: refused, kept
    docker.objects["container"]["c2"] = {lo.COMPOSE_PROJECT_LABEL: "other"}
    # an object that joined the project after the claim is not journalled
    docker.objects["container"]["late"] = dict(lab)
    released = lo.release_docker(journal, docker)
    assert released.state is Probe.PRESENT and released.value is not None
    out = {o.ident: r for o, r in released.value}
    assert out == {
        "c1": Removal.REMOVED,
        "c2": Removal.REFUSED,
        "n1": Removal.REMOVED,
        "v1": Removal.REMOVED,
    }
    assert [k for k, _ in docker.removed] == ["container", "network", "volume"]
    assert set(docker.objects["container"]) == {"c2", "late", "foreign"}


def test_claim_compose_needs_this_attempts_vacancy_on_this_daemon(journal) -> None:
    # codex 67438484b #2: a listing alone never grants cleanup rights
    docker = FakeDocker()
    project = f"precis-test-land-td42-{journal.attempt.nonce}"
    docker.objects["container"]["c1"] = {lo.COMPOSE_PROJECT_LABEL: project}
    assert lo.claim_compose(journal, docker, project).state is Probe.UNKNOWN
    assert _held(journal) == []
    # vacancy proven on ANOTHER daemon does not count here
    elsewhere = FakeDocker(endpoint="unix:///other.sock")
    assert lo.compose_vacant(journal, elsewhere, project) is True
    assert lo.claim_compose(journal, docker, project).state is Probe.UNKNOWN
    # one vacancy, one claim: a retried or overlapping claim gets nothing
    empty = FakeDocker()
    assert lo.compose_vacant(journal, empty, project) is True
    empty.objects["container"]["c9"] = {lo.COMPOSE_PROJECT_LABEL: project}
    assert lo.claim_compose(journal, empty, project).state is Probe.PRESENT
    empty.objects["container"]["c10"] = {lo.COMPOSE_PROJECT_LABEL: project}
    assert lo.claim_compose(journal, empty, project).state is Probe.UNKNOWN
    assert [o.ident for o in _held(journal)] == ["c9"]


def test_release_docker_keeps_an_unreadable_journal_unknown(
    journal, root: Path
) -> None:
    # codex 67438484b #11: unreadable is not "nothing to release"
    docker = FakeDocker()
    (root / journal.name).write_text("{not json\n", encoding="utf-8")
    # behaviour first (any API): an unreadable journal must not answer the
    # same as "nothing to release" — before the fix both were []
    unreadable = lo.release_docker(journal, docker)
    (root / journal.name).unlink()
    assert unreadable != lo.release_docker(journal, docker)
    assert lo.release_docker(journal, docker).value == []
    (root / journal.name).write_text("{not json\n", encoding="utf-8")
    assert lo.release_docker(journal, docker).state is Probe.UNKNOWN


def test_claim_compose_refuses_a_name_without_the_nonce(journal) -> None:
    docker = FakeDocker()
    docker.objects["container"]["c1"] = {
        lo.COMPOSE_PROJECT_LABEL: "precis-test-land-td42"
    }
    assert lo.compose_vacant(journal, docker, "precis-test-land-td42") is False
    assert (
        lo.claim_compose(journal, docker, "precis-test-land-td42").state
        is Probe.UNKNOWN
    )
    assert _held(journal) == []


def test_claim_compose_with_a_failed_listing_is_unknown(journal) -> None:
    docker = FakeDocker()
    project = f"p-{journal.attempt.nonce}"
    assert lo.compose_vacant(journal, docker, project) is True
    docker.objects["container"]["c1"] = {lo.COMPOSE_PROJECT_LABEL: project}
    docker.broken.add("network")
    got = lo.claim_compose(journal, docker, project)
    assert got.state is Probe.UNKNOWN
    assert [o.ident for o in _held(journal)] == ["c1"]  # what was claimed stays


# ------------------------------------------- (4) the seam port and pins


def test_seam_git_runs_the_existing_seam_with_the_git_dir() -> None:
    import subprocess

    seen: list[tuple[list[str], Path]] = []

    def seam(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        seen.append((args, cwd))
        return subprocess.CompletedProcess(args, 0, f"refs/heads/x {SHA_A}\n", "")

    port = lo.SeamGit(lambda a, c: seam(a, c))
    assert lo.ref_state(port, "/hub", "refs/heads/x").value == SHA_A
    assert seen[0][0][0] == "--git-dir=/hub" and seen[0][1] == Path("/")

    def hang(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(args, 300)

    assert lo.ref_state(lo.SeamGit(hang), "/hub", "refs/heads/x").state is Probe.UNKNOWN


def test_worker_pins_resolve_once_per_process(monkeypatch, tmp_path: Path) -> None:
    base = tmp_path.resolve()
    _stub(base / "trusted", "git", "exit 0\n")
    calls: list[list[str]] = []

    def pin(
        names: Iterable[str], dirs: Sequence[str] = lo.TRUSTED_DIRS, **kw: object
    ) -> lo.Pins:
        names = list(names)
        calls.append(names)
        if names == ["docker"]:
            raise lo.Unpinned("docker: not in the trusted dirs")
        return lo.Pins({"git": str(base / "trusted" / "git")}, (str(base / "trusted"),))

    monkeypatch.setattr(lo, "pin_executables", pin)
    monkeypatch.setattr(lo, "_WORKER_EXES", {})
    monkeypatch.setattr(lo, "_WORKER_DIRS", {})
    monkeypatch.setattr(lo, "_WORKER_UNPINNED", {})
    first = lo.worker_pins()
    assert first["git"] == str(base / "trusted" / "git")
    assert lo.PinnedGit.worker({}).exe == first["git"]
    for _ in range(2):
        with pytest.raises(lo.Unpinned):
            lo.worker_pins(("docker",))
    assert calls == [["git"], ["docker"]]
    monkeypatch.setenv("PATH", "/tmp/cand")
    assert lo.worker_pins().search_path == str(base / "trusted")


# ------------------------------------------- (1) worktrees, real tmp git


def _worktree_rig(real_git: lo.PinnedGit, tmp_path: Path) -> tuple[str, str, Path]:
    base = tmp_path.resolve()
    hub = str(base / "hub.git")
    assert real_git.run(hub, ["init", "--bare", "-q", hub], 10).rc == 0
    sha = _commit(real_git, hub, "c")
    trees = base / "trees"
    trees.mkdir(mode=0o700)
    return hub, sha, trees


def test_remove_worktree_removes_that_tree_and_its_admin_entry_only(
    real_git, tmp_path: Path, attempt
) -> None:
    hub, sha, trees = _worktree_rig(real_git, tmp_path)
    vd = lo.VerifiedDir.open_root(str(trees)).value
    assert vd is not None
    with vd:
        journal = lo.Journal(vd, attempt)
        tree = lo.make_dir(journal, vd, "pr-73")
        assert tree is not None
        path = f"{trees}/pr-73"
        assert (
            real_git.run(hub, ["worktree", "add", "-q", "--detach", path, sha], 30).rc
            == 0
        )
        # someone else's worktree in the same repo
        theirs = f"{trees}/theirs"
        assert (
            real_git.run(hub, ["worktree", "add", "-q", "--detach", theirs, sha], 30).rc
            == 0
        )
        admin = lo.VerifiedDir.open_root(f"{hub}/worktrees").value
        assert admin is not None
        with admin:
            owned = lo.claim_worktree(journal, vd, tree, admin)
            assert owned is not None and owned.entry == "pr-73"
            assert lo.remove_worktree(journal, vd, admin, owned) is Removal.REMOVED
            assert lo.remove_worktree(journal, vd, admin, owned) is Removal.REFUSED
    assert not os.path.lexists(path)
    assert not os.path.lexists(f"{hub}/worktrees/pr-73")
    assert os.path.isdir(theirs) and os.path.isdir(f"{hub}/worktrees/theirs")
    listed = real_git.run(hub, ["worktree", "list", "--porcelain"], 10)
    assert theirs in listed.out and path not in listed.out


def test_claim_worktree_refuses_a_tree_not_ours_or_a_mismatched_link(
    real_git, tmp_path: Path, attempt
) -> None:
    hub, sha, trees = _worktree_rig(real_git, tmp_path)
    vd = lo.VerifiedDir.open_root(str(trees)).value
    assert vd is not None
    with vd:
        journal = lo.Journal(vd, attempt)
        path = f"{trees}/pre"
        os.mkdir(path)  # NOT made by this attempt
        assert (
            real_git.run(hub, ["worktree", "add", "-q", "--detach", path, sha], 30).rc
            == 0
        )
        st = os.stat(path)
        forged = lo.OwnedPath(
            vd.path, vd.dev, vd.ino, "pre", st.st_dev, st.st_ino, True
        )
        admin = lo.VerifiedDir.open_root(f"{hub}/worktrees").value
        assert admin is not None
        with admin:
            assert lo.claim_worktree(journal, vd, forged, admin) is None
            tree = lo.make_dir(journal, vd, "ours")
            assert tree is not None
            ours = f"{trees}/ours"
            assert (
                real_git.run(
                    hub, ["worktree", "add", "-q", "--detach", ours, sha], 30
                ).rc
                == 0
            )
            # the admin entry's back-link names another tree: refused
            (Path(hub) / "worktrees" / "ours" / "gitdir").write_text(
                f"{path}/.git\n", encoding="utf-8"
            )
            assert lo.claim_worktree(journal, vd, tree, admin) is None


def test_remove_worktree_refuses_a_swapped_admin_entry(
    real_git, tmp_path: Path, attempt
) -> None:
    hub, sha, trees = _worktree_rig(real_git, tmp_path)
    vd = lo.VerifiedDir.open_root(str(trees)).value
    assert vd is not None
    with vd:
        journal = lo.Journal(vd, attempt)
        tree = lo.make_dir(journal, vd, "t")
        assert tree is not None
        assert (
            real_git.run(
                hub, ["worktree", "add", "-q", "--detach", f"{trees}/t", sha], 30
            ).rc
            == 0
        )
        admin = lo.VerifiedDir.open_root(f"{hub}/worktrees").value
        assert admin is not None
        with admin:
            owned = lo.claim_worktree(journal, vd, tree, admin)
            assert owned is not None
            entry = Path(hub) / "worktrees" / "t"
            os.rename(entry, entry.with_name("t.ours"))
            entry.mkdir()
            (entry / "precious").write_text("keep", encoding="utf-8")
            assert lo.remove_worktree(journal, vd, admin, owned) is Removal.REFUSED
    assert (Path(hub) / "worktrees" / "t" / "precious").read_text(
        encoding="utf-8"
    ) == "keep"


# ----------------------------- (2) credentialed fetch via ops, real tmp git


class RecordingGit:
    def __init__(self, inner: lo.GitPort, name: str, log: list) -> None:
        self.inner, self.name, self.log = inner, name, log

    def run(self, git_dir: str, args: Sequence[str], timeout: float) -> lo.GitResult:
        self.log.append((self.name, git_dir, list(args)))
        return self.inner.run(git_dir, args, timeout)


def test_fetch_via_ops_writes_only_fetch_head_and_confines_the_credential(
    real_git, tmp_path: Path, attempt
) -> None:
    base = tmp_path.resolve()
    origin, hub = str(base / "origin.git"), str(base / "hub.git")
    for gd in (origin, hub):
        assert real_git.run(gd, ["init", "--bare", "-q", gd], 10).rc == 0
    tip = _commit(real_git, origin, "tip")
    assert real_git.run(origin, ["update-ref", "refs/heads/slice/42", tip], 10).rc == 0
    ops_root = base / "ops"
    ops_root.mkdir(mode=0o700)
    log: list = []
    plain = RecordingGit(real_git, "plain", log)
    cred = RecordingGit(real_git.with_env({"PRECIS_TEST_CREDENTIAL": "x"}), "cred", log)
    vd = lo.VerifiedDir.open_root(str(ops_root)).value
    assert vd is not None
    with vd:
        journal = lo.Journal(vd, attempt)
        got = lo.fetch_via_ops(
            journal, plain, cred, vd, hub, origin, "refs/heads/slice/42", expect=tip
        )
        assert got.state is Probe.PRESENT and got.value == tip
        bad = lo.fetch_via_ops(
            journal,
            plain,
            cred,
            vd,
            hub,
            origin,
            "refs/heads/slice/42",
            expect="c" * 40,
        )
        assert bad.state is Probe.UNKNOWN
    # codex 77cf53602 #5: a LOCAL source never gets the credential — the
    # credential port is for an https remote only; the plain port did the
    # two remote fetches
    assert [c for c in log if c[0] == "cred"] == []
    plain_remote = [c for c in log if c[2][0] == "fetch" and origin in c[2]]
    assert len(plain_remote) == 2 and all(c[0] == "plain" for c in plain_remote)
    # the hub gained no ref, only FETCH_HEAD; the ops repositories are gone
    refs = real_git.run(hub, ["for-each-ref", "--format=%(refname)"], 10)
    assert refs.rc == 0 and refs.out.strip() == ""
    head = real_git.run(hub, ["rev-parse", "FETCH_HEAD"], 10)
    assert head.out.strip() == tip
    assert [p.name for p in ops_root.iterdir() if p.name.startswith("ops-")] == []


# -------------------- adopting the executor's submit intent (7a-3c adoption)

HERE = "this-host"
INTENT = "c" * 32


@pytest.fixture
def here(monkeypatch: pytest.MonkeyPatch) -> None:
    from precis.workers import admission

    monkeypatch.setattr(admission, "local_host", lambda: HERE)


def _submit_ctx(nonce: object = INTENT, **extra: object) -> FakeCtx:
    meta: dict = {
        "submit_attempt": nonce,
        "submit_host": HERE,
        "submit_started_at": "2026-12-11T16:00:00Z",
    }
    meta.update(extra)
    return FakeCtx(meta)


def _run_dir(root: Path, nonce: str = INTENT, todo: int = 42) -> Path:
    path = root / f"td{todo}" / nonce
    path.mkdir(parents=True, mode=0o700)
    return path


def _adopt(
    ctx: FakeCtx, root: Path, vdir: lo.VerifiedDir, uid: int | None = None
) -> Found[lo.Attempt]:
    return lo.adopt_attempt(ctx, 42, 901, root=str(root), journal_dir=vdir, uid=uid)


def test_adopt_takes_the_jobs_own_submit_intent(here, vdir, root: Path) -> None:
    _run_dir(root)
    ctx = _submit_ctx()
    got = _adopt(ctx, root, vdir)
    assert got.state is Probe.PRESENT and got.value == lo.Attempt(42, 901, INTENT)
    assert lo.job_attempt(ctx, 42, 901).value == got.value
    # the signature takes the JOB: there is no parameter for a nonce
    import inspect

    assert "nonce" not in inspect.signature(lo.adopt_attempt).parameters
    assert lo.adopt_attempt(
        FakeCtx(), 42, 901, root=str(root), journal_dir=vdir
    ).state is (Probe.ABSENT)


@pytest.mark.parametrize(
    "nonce", ["C" * 32, "c" * 31, "c" * 33, 12345, "../td43/" + "c" * 24, "g" * 32, ""]
)
def test_adopt_refuses_an_intent_that_is_not_32_lowercase_hex(
    here, vdir, root: Path, nonce: object
) -> None:
    (root / "td42").mkdir()
    ctx = _submit_ctx(nonce)
    assert _adopt(ctx, root, vdir).state is Probe.UNKNOWN
    assert lo.ATTEMPT_META_KEY not in ctx.db


@pytest.mark.parametrize(
    "extra", [{"submit_host": "another-host"}, {"submit_started_at": None}]
)
def test_adopt_refuses_another_hosts_or_an_unstarted_intent(
    here, vdir, root: Path, extra: dict
) -> None:
    _run_dir(root)
    ctx = _submit_ctx(**extra)
    assert _adopt(ctx, root, vdir).state is Probe.UNKNOWN
    assert lo.ATTEMPT_META_KEY not in ctx.db


def test_adopt_refuses_a_missing_dir_or_another_jobs(here, vdir, root: Path) -> None:
    ctx = _submit_ctx()
    (root / "td42").mkdir()
    assert _adopt(ctx, root, vdir).state is Probe.UNKNOWN  # no run dir
    _run_dir(root, todo=43)  # another todo's job made this one
    assert _adopt(ctx, root, vdir).state is Probe.UNKNOWN
    assert lo.ATTEMPT_META_KEY not in ctx.db


def test_adopt_refuses_a_run_dir_of_another_account(
    here, vdir, tmp_path: Path, monkeypatch
) -> None:
    base = tmp_path.resolve()
    host = HostShape(base, monkeypatch)
    ops = host.mkdir(base / "tmp" / "precis-slice-ops", 0, 0o1777)
    host.set(base / "tmp", 0, 0o1777)
    host.mkdir(ops / "td42", WORKER, 0o755)
    host.mkdir(ops / "td42" / INTENT, OTHER, 0o755)
    ctx = _submit_ctx()
    assert _adopt(ctx, ops, vdir, uid=WORKER).state is Probe.UNKNOWN
    host.set(ops / "td42" / INTENT, WORKER, 0o755)
    assert _adopt(ctx, ops, vdir, uid=WORKER).state is Probe.PRESENT


def test_adopt_refuses_a_writable_or_symlinked_run_dir(
    here, vdir, root: Path, tmp_path: Path
) -> None:
    run = _run_dir(root)
    run.chmod(0o777)
    ctx = _submit_ctx()
    assert _adopt(ctx, root, vdir).state is Probe.UNKNOWN
    run.rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    run.symlink_to(elsewhere)
    assert _adopt(ctx, root, vdir).state is Probe.UNKNOWN
    assert lo.ATTEMPT_META_KEY not in ctx.db


def test_adopt_never_overwrites_a_persisted_attempt(here, vdir, root: Path) -> None:
    _run_dir(root)
    persisted = {"todo_id": 42, "job_id": 901, "nonce": "d" * 32}
    ctx = _submit_ctx(**{lo.ATTEMPT_META_KEY: dict(persisted)})
    assert _adopt(ctx, root, vdir).state is Probe.UNKNOWN
    assert ctx.meta[lo.ATTEMPT_META_KEY] == persisted
    bad = _submit_ctx(**{lo.ATTEMPT_META_KEY: "garbage"})
    assert _adopt(bad, root, vdir).state is Probe.UNKNOWN
    assert bad.meta[lo.ATTEMPT_META_KEY] == "garbage"


def test_adopt_journals_nothing_retroactively(here, vdir, root: Path) -> None:
    _run_dir(root)
    same = lo.Attempt(42, 901, INTENT)
    before = lo.create_file(lo.Journal(vdir, same), vdir, "made-before", b"x")
    assert before is not None
    ctx = _submit_ctx()
    got = _adopt(ctx, root, vdir)
    assert got.value == same
    journal = lo.Journal(vdir, same)
    assert journal.holds(before) is Probe.ABSENT
    assert lo.remove_path(journal, vdir, before) is Removal.REFUSED
    assert (root / "made-before").exists()
    after = lo.create_file(journal, vdir, "made-after", b"y")
    assert after is not None and journal.holds(after) is Probe.PRESENT
    # a resume re-adopts: a restore, no new adoption point, ownership kept
    lines = (root / journal.name).read_text(encoding="utf-8").count("\n")
    assert _adopt(ctx, root, vdir).value == same
    assert (root / journal.name).read_text(encoding="utf-8").count("\n") == lines
    assert journal.holds(after) is Probe.PRESENT


# ------------------- ruling (a): submit-time attempt dirs (create_attempt_dir)


def _create(
    ctx: FakeCtx, root: Path, vdir: lo.VerifiedDir, uid: int | None = None
) -> Found[tuple[lo.Attempt, lo.VerifiedDir]]:
    got = lo.create_attempt_dir(ctx, 42, 901, root=str(root), journal_dir=vdir, uid=uid)
    if got.value is not None:
        got.value[1].close()
    return got


def test_create_attempt_dir_fresh_is_exclusive_journalled_and_persisted(
    here, vdir, root: Path
) -> None:
    import inspect

    assert "nonce" not in inspect.signature(lo.create_attempt_dir).parameters
    ctx = _submit_ctx()
    got = _create(ctx, root, vdir)
    assert got.state is Probe.PRESENT and got.value is not None
    attempt = got.value[0]
    assert attempt == lo.Attempt(42, 901, INTENT)
    run = root / "td42" / INTENT
    st = os.lstat(run)
    assert stat.S_ISDIR(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o700
    assert lo.job_attempt(ctx, 42, 901).value == attempt
    held = _held(lo.Journal(vdir, attempt))
    assert [(o.name, o.ino) for o in held if isinstance(o, lo.OwnedPath)] == [
        (INTENT, st.st_ino)
    ]


def test_create_attempt_dir_that_exists_and_is_ours_is_taken_not_remade(
    here, vdir, root: Path
) -> None:
    ctx = _submit_ctx()
    first = _create(ctx, root, vdir)
    assert first.value is not None
    ino = os.lstat(root / "td42" / INTENT).st_ino
    (root / "td42" / INTENT / "pid").write_text("123", encoding="utf-8")
    again = _create(ctx, root, vdir)  # a resume: the journal says we made it
    assert again.state is Probe.PRESENT and again.value is not None
    assert again.value[0] == first.value[0]
    assert os.lstat(root / "td42" / INTENT).st_ino == ino
    assert (root / "td42" / INTENT / "pid").read_text(encoding="utf-8") == "123"
    journal = lo.Journal(vdir, first.value[0])
    assert any(isinstance(o, lo.OwnedPath) and o.ino == ino for o in _held(journal))


def test_create_attempt_dir_that_exists_and_is_not_ours_is_refused(
    here, vdir, tmp_path: Path, monkeypatch
) -> None:
    base = tmp_path.resolve()
    host = HostShape(base, monkeypatch)
    ops = host.mkdir(base / "tmp" / "precis-slice-ops", 0, 0o1777)
    host.set(base / "tmp", 0, 0o1777)
    host.mkdir(ops / "td42", WORKER, 0o755)
    squat = host.mkdir(ops / "td42" / INTENT, OTHER, 0o755)
    (squat / "planted").write_text("x", encoding="utf-8")
    ctx = _submit_ctx()
    got = _create(ctx, ops, vdir, uid=WORKER)
    assert got.state is Probe.UNKNOWN
    assert lo.ATTEMPT_META_KEY not in ctx.db
    assert (squat / "planted").read_text(encoding="utf-8") == "x"


def test_create_attempt_dir_that_exists_writable_or_as_a_link_is_refused(
    here, vdir, root: Path, tmp_path: Path
) -> None:
    run = _run_dir(root)
    run.chmod(0o777)
    ctx = _submit_ctx()
    assert _create(ctx, root, vdir).state is Probe.UNKNOWN
    run.rmdir()
    (tmp_path / "elsewhere").mkdir()
    run.symlink_to(tmp_path / "elsewhere")
    assert _create(ctx, root, vdir).state is Probe.UNKNOWN
    assert lo.ATTEMPT_META_KEY not in ctx.db


def test_create_attempt_dir_refuses_a_differing_persisted_attempt(
    here, vdir, root: Path
) -> None:
    persisted = {"todo_id": 42, "job_id": 901, "nonce": "d" * 32}
    ctx = _submit_ctx(**{lo.ATTEMPT_META_KEY: dict(persisted)})
    assert _create(ctx, root, vdir).state is Probe.UNKNOWN
    assert ctx.meta[lo.ATTEMPT_META_KEY] == persisted
    assert not (root / "td42" / INTENT).exists()


def test_create_attempt_dir_refuses_a_bad_or_foreign_intent(
    here, vdir, root: Path
) -> None:
    for ctx in (_submit_ctx("C" * 32), _submit_ctx(submit_host="another-host")):
        assert _create(ctx, root, vdir).state is Probe.UNKNOWN
    assert _create(FakeCtx(), root, vdir).state is Probe.ABSENT
    assert not (root / "td42").exists() or not any((root / "td42").iterdir())


# ===================== FIX round on 67438484b (codex + Gemini xhigh)


def test_container_removal_removes_the_container_alone(tmp_path: Path) -> None:
    # codex #1: `docker rm -v` also removed anonymous volumes, unjournalled
    base = tmp_path.resolve()
    marks = base / "marks"
    marks.mkdir()
    _stub(base / "trusted", "docker", f'echo "$@" >> "{marks}/ran"\n')
    pins = lo.pin_executables(["docker"], [str(base / "trusted")], owners={os.getuid()})
    docker = lo.PinnedDocker(
        pins["docker"], lo.child_env(pins, set_={"DOCKER_HOST": ENDPOINT}), ENDPOINT
    )
    assert docker.rm("container", "c1") is True
    assert (marks / "ran").read_text(encoding="utf-8") == "rm -f -- c1\n"


def test_a_stale_context_never_appends_a_second_adoption_point(
    here, vdir, root: Path
) -> None:
    # codex #4 / Gemini #1: the real set_meta leaves ctx.meta stale; a second
    # create/adopt in the same process must not hide what the first journalled
    ctx = _submit_ctx()
    first = _create(ctx, root, vdir)
    assert first.value is not None
    attempt = first.value[0]
    journal = lo.Journal(vdir, attempt)
    held = _held(journal)
    assert len(held) == 1
    for again in (ctx, _stale(ctx)):  # the same and a stale snapshot
        assert _adopt(again, root, vdir).value == attempt
        assert _create(again, root, vdir).value is not None
    assert lo.job_attempt(_stale(ctx), 42, 901).value == attempt
    assert _adopt(_stale(ctx), root, vdir).value == attempt
    text = (root / journal.name).read_text(encoding="utf-8")
    assert text.count('"type": "begin"') == 1
    assert _held(journal) == held


@pytest.mark.parametrize("job,todo", [(900, 42), (901, 43)])
def test_adopt_and_create_refuse_another_jobs_identity(
    here, vdir, root: Path, job: int, todo: int
) -> None:
    # codex #3: a context for job A cannot act under job B's identity,
    # including another job of the SAME todo
    _run_dir(root)
    meta = {
        "submit_attempt": INTENT,
        "submit_host": HERE,
        "submit_started_at": "2026-12-11T16:00:00Z",
    }
    ctx = FakeCtx(meta, job=job, todo=todo)
    assert _adopt(ctx, root, vdir).state is Probe.UNKNOWN
    assert _create(ctx, root, vdir).state is Probe.UNKNOWN
    assert ctx.writes == [] and lo.ATTEMPT_META_KEY not in ctx.db


def test_a_group_or_other_writable_file_is_not_trusted(
    vdir, journal, root: Path
) -> None:
    # codex #6: owner alone is not enough; another account could rewrite it
    (root / "exit").write_text("0\n", encoding="utf-8")
    (root / "exit").chmod(0o646)
    assert vdir.read_regular("exit").state is Probe.UNKNOWN
    (root / "exit").chmod(0o664)
    assert vdir.read_regular("exit").state is Probe.UNKNOWN
    (root / "exit").chmod(0o644)
    assert vdir.read_regular("exit").state is Probe.PRESENT
    owned = lo.create_file(journal, vdir, "made", b"x")
    assert owned is not None
    (root / journal.name).chmod(0o666)
    assert journal.entries().state is Probe.UNKNOWN
    assert lo.create_file(journal, vdir, "made-2", b"y") is None
    assert not (root / "made-2").exists()


def test_pinning_checks_every_ancestor(tmp_path: Path) -> None:
    # codex #7: a trusted leaf and parent beneath a writable ancestor
    base = tmp_path.resolve()
    loose = base / "loose"
    _stub(loose / "a" / "bin", "git", "exit 0\n")
    (loose / "a").chmod(0o755)
    loose.chmod(0o777)
    with pytest.raises(lo.Unpinned, match="group/other-writable"):
        lo.pin_executables(["git"], [str(loose / "a" / "bin")], owners={os.getuid()})
    loose.chmod(0o755)
    pins = lo.pin_executables(["git"], [str(loose / "a" / "bin")], owners={os.getuid()})
    assert pins.dirs == (str(loose / "a" / "bin"),)


def test_worker_pins_root_only_is_its_own_policy(monkeypatch, tmp_path: Path) -> None:
    # 7a-3d gap: the host lander pins from root-owned system dirs only
    seen: list[object] = []

    def pin(names: Iterable[str], dirs: Sequence[str] = (), **kw: object) -> lo.Pins:
        seen.append(kw.get("owners"))
        return lo.Pins({"git": "/usr/bin/git"}, ("/usr/bin",))

    monkeypatch.setattr(lo, "pin_executables", pin)
    monkeypatch.setattr(lo, "_WORKER_EXES", {})
    monkeypatch.setattr(lo, "_WORKER_DIRS", {})
    monkeypatch.setattr(lo, "_WORKER_UNPINNED", {})
    assert lo.worker_pins(root_only=True)["git"] == "/usr/bin/git"
    lo.worker_pins(root_only=True)
    lo.worker_pins()
    assert seen == [frozenset({0}), None]


def test_a_retried_removal_never_acts_on_a_recreated_object(journal) -> None:
    # codex #8: after a successful removal the authority is consumed
    git = FakeGit()
    owned = lo.create_ref(journal, git, "/g", "refs/heads/p", SHA_A)
    assert owned is not None
    assert lo.delete_git_ref(journal, git, owned) is Removal.REMOVED
    git.refs["/g"]["refs/heads/p"] = SHA_A  # a later job, same ref, same sha
    assert lo.delete_git_ref(journal, git, owned) is Removal.REFUSED
    assert git.refs["/g"]["refs/heads/p"] == SHA_A
    assert journal.holds(owned) is Probe.ABSENT


def test_a_removal_of_something_gone_also_consumes_the_authority(
    vdir, journal, root: Path
) -> None:
    owned = lo.create_file(journal, vdir, "exit", b"0\n")
    assert owned is not None
    os.unlink(root / "exit")
    assert lo.remove_path(journal, vdir, owned) is Removal.GONE
    assert journal.holds(owned) is Probe.ABSENT
    assert lo.remove_path(journal, vdir, owned) is Removal.REFUSED


def test_fetch_via_ops_keeps_the_worker_owned_source_guard(
    real_git, tmp_path: Path, attempt, monkeypatch
) -> None:
    # codex #9: the credential never reaches a candidate-account source
    from precis.utils import run_as

    base = tmp_path.resolve()
    origin, hub = str(base / "origin.git"), str(base / "hub.git")
    for gd in (origin, hub):
        assert real_git.run(gd, ["init", "--bare", "-q", gd], 10).rc == 0
    ops_root = base / "ops"
    ops_root.mkdir(mode=0o700)
    log: list = []
    cred = RecordingGit(real_git, "cred", log)
    vd = lo.VerifiedDir.open_root(str(ops_root)).value
    assert vd is not None
    with vd:
        journal = lo.Journal(vd, attempt)
        monkeypatch.setattr(
            run_as, "path_account", lambda p: "candidate" if str(p) == origin else None
        )
        for url in (origin, f"file://{origin}", "ssh://host.invalid/r.git", "/nope"):
            got = lo.fetch_via_ops(
                journal, real_git, cred, vd, hub, url, "refs/heads/x"
            )
            assert got.state is Probe.UNKNOWN
        monkeypatch.setattr(
            run_as, "path_account", lambda p: "candidate" if str(p) == hub else None
        )
        got = lo.fetch_via_ops(
            journal,
            real_git,
            cred,
            vd,
            hub,
            "https://example.invalid/r.git",
            "refs/heads/x",
        )
        assert got.state is Probe.UNKNOWN
    assert log == []
    assert [p.name for p in ops_root.iterdir() if p.name.startswith("ops-")] == []


def test_a_broken_ref_is_unknown_and_the_zero_sha_is_never_created(
    real_git, journal, tmp_path: Path
) -> None:
    # codex should-fix 10
    hub = str(tmp_path.resolve() / "hub.git")
    assert real_git.run(hub, ["init", "--bare", "-q", hub], 10).rc == 0
    (Path(hub) / "refs" / "heads" / "broken").write_text(
        "not-an-object-id\n", encoding="utf-8"
    )
    assert lo.ref_state(real_git, hub, "refs/heads/broken").state is Probe.UNKNOWN
    with pytest.raises(ValueError):
        lo.create_ref(journal, real_git, hub, "refs/heads/z", "0" * 40)


def test_create_attempt_dir_takes_nothing_after_its_own_create_was_swapped(
    here, vdir, root: Path, monkeypatch
) -> None:
    # Gemini should-fix 2: the adopt fallback is for a LOST RACE only
    real = lo._make_attempt_dir

    def swapped(journal: lo.Journal, parent: lo.VerifiedDir) -> Found[lo.VerifiedDir]:
        got = real(journal, parent)
        assert got.value is not None
        got.value.close()
        run = root / "td42" / INTENT
        os.rename(run, run.with_name("moved"))
        run.mkdir(mode=0o700)
        return Found.unknown("swapped after create")

    real_r6 = getattr(lo, "_attempt_dir", None)

    def swapped_r6(
        journal: lo.Journal, parent: lo.VerifiedDir
    ) -> tuple[Found[lo.VerifiedDir], bool]:
        assert real_r6 is not None
        got, existed = real_r6(journal, parent)
        assert got.value is not None and not existed
        got.value.close()
        run = root / "td42" / INTENT
        os.rename(run, run.with_name("moved"))
        run.mkdir(mode=0o700)
        return Found.unknown("swapped after create"), False  # ours, then swapped

    monkeypatch.setattr(lo, "_make_attempt_dir", swapped)
    monkeypatch.setattr(lo, "_attempt_dir", swapped_r6, raising=False)
    assert _create(_submit_ctx(), root, vdir).state is Probe.UNKNOWN


def test_make_dir_leaves_an_untrusted_entry_alone(
    vdir, journal, root: Path, monkeypatch
) -> None:
    # Gemini should-fix 4: a failed trust check never removes what is there
    monkeypatch.setattr(lo, "_trusted_st", lambda st, uid: "swapped in")
    assert lo.make_dir(journal, vdir, "d") is None
    assert (root / "d").is_dir()


@pytest.mark.parametrize(
    "src",
    [
        "git.run(gd, args=['update-ref', '-d', ref, sha], timeout=30)",
        "git.run(git_dir=gd, args=['branch', '-D', name], timeout=30)",
        "git.run(gd, ['branch', '-Df', name], 30)",
        "git.run(gd, ['fetch', '--prune', 'origin'], 30)",
        "git.run(gd, ['fetch', '-p', 'origin'], 30)",
        "git.run(gd, ['remote', 'prune', 'origin'], 30)",
    ],
)
def test_ratchet_flags_keyword_combined_and_prune_deletes(src: str) -> None:
    assert _port_delete_sites(ast.parse(src), False)


@pytest.mark.parametrize(
    "src",
    [
        "git.run(gd, ['update-ref', *flags], 30)",
        "git.run(gd, [verb, '-d', ref], 30)",
        "git.run(gd, [], 30)",
    ],
)
def test_ratchet_counts_dynamic_verbs_where_the_primitive_is_imported(src: str) -> None:
    assert _port_delete_sites(ast.parse(src), True)
    assert not _port_delete_sites(
        ast.parse("subprocess.run(args=['git', 'log'])"), True
    )


# ============ additions for 7a-3c: ensure_dir, new_attempt_dir, job_run


def test_ensure_dir_is_idempotent_trusted_and_never_journalled(
    vdir, root: Path
) -> None:
    first = lo.ensure_dir(vdir, "verify-runs")
    assert first.state is Probe.PRESENT and first.value is not None
    ino = first.value.ino
    first.value.close()
    assert stat.S_IMODE(os.stat(root / "verify-runs").st_mode) == 0o700
    again = lo.ensure_dir(vdir, "verify-runs")
    assert again.value is not None and again.value.ino == ino
    again.value.close()
    # no journal: only the directory and the parent's registry lock file
    assert sorted(p.name for p in root.iterdir()) == [lo.DIRS_REGISTRY, "verify-runs"]
    assert (root / lo.DIRS_REGISTRY).read_text(encoding="utf-8") == ""
    assert (root / "verify-runs" / lo.PERSISTENT_MARK).is_file()


def test_ensure_dir_refuses_an_untrusted_existing_entry(
    vdir, root: Path, tmp_path: Path
) -> None:
    (root / "shared").mkdir()
    (root / "shared").chmod(0o777)
    assert lo.ensure_dir(vdir, "shared").state is Probe.UNKNOWN
    assert stat.S_IMODE(os.stat(root / "shared").st_mode) == 0o777
    (root / "link").symlink_to(tmp_path)
    assert lo.ensure_dir(vdir, "link").state is Probe.UNKNOWN
    assert (root / "link").is_symlink()
    (root / "file").write_text("x", encoding="utf-8")
    assert lo.ensure_dir(vdir, "file").state is Probe.UNKNOWN


def test_a_dir_from_ensure_dir_is_never_removable(vdir, journal, root: Path) -> None:
    # binding: what the journal does not record no remove op can take
    got = lo.ensure_dir(vdir, "land-harness")
    assert got.value is not None
    got.value.close()
    st = os.stat(root / "land-harness")
    forged = lo.OwnedPath(
        vdir.path, vdir.dev, vdir.ino, "land-harness", st.st_dev, st.st_ino, True
    )
    assert lo.remove_path(journal, vdir, forged) is Removal.REFUSED
    assert (root / "land-harness").is_dir()


def test_new_attempt_dir_order_root_then_td_then_attempt_then_dir(
    vdir, root: Path
) -> None:
    ctx = FakeCtx()
    got = lo.new_attempt_dir(ctx, 42, 901, root=str(root))
    assert got.state is Probe.PRESENT and got.value is not None
    attempt, run = got.value
    run.close()
    assert ctx.db[lo.ATTEMPT_META_KEY]["nonce"] == attempt.nonce
    path = root / "td42" / attempt.nonce
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(root / "td42").st_mode) == 0o700
    td = vdir.open_dir("td42").value
    assert td is not None
    with td:
        held = _held(lo.Journal(td, attempt))
    assert [(o.name, o.ino) for o in held if isinstance(o, lo.OwnedPath)] == [
        (attempt.nonce, os.stat(path).st_ino)
    ]


def test_new_attempt_dir_refuses_an_untrusted_root_before_any_meta_write(
    root: Path,
) -> None:
    root.chmod(0o777)
    try:
        ctx = FakeCtx()
        assert lo.new_attempt_dir(ctx, 42, 901, root=str(root)).state is Probe.UNKNOWN
        assert ctx.writes == [] and lo.ATTEMPT_META_KEY not in ctx.db
        assert not (root / "td42").exists()
    finally:
        root.chmod(0o700)
    (root / "td42").mkdir()
    (root / "td42").chmod(0o777)
    ctx = FakeCtx()
    assert lo.new_attempt_dir(ctx, 42, 901, root=str(root)).state is Probe.UNKNOWN
    assert ctx.writes == []
    other = FakeCtx(job=900)
    assert lo.new_attempt_dir(other, 42, 901, root=str(root)).state is Probe.UNKNOWN
    assert other.writes == []


def test_new_attempt_dir_uses_a_persisted_attempt_and_refuses_an_unreadable_one(
    vdir, root: Path
) -> None:
    persisted = {"todo_id": 42, "job_id": 901, "nonce": "e" * 32}
    ctx = FakeCtx({lo.ATTEMPT_META_KEY: dict(persisted)})
    got = lo.new_attempt_dir(ctx, 42, 901, root=str(root))
    assert got.value is not None
    got.value[1].close()
    assert got.value[0].nonce == "e" * 32 and ctx.writes == []
    # its dir now exists: a second call takes it by the adopt rule
    again = lo.new_attempt_dir(ctx, 42, 901, root=str(root))
    assert again.value is not None
    again.value[1].close()
    assert again.value[0].nonce == "e" * 32
    (root / "td42" / ("e" * 32)).chmod(0o777)
    assert lo.new_attempt_dir(ctx, 42, 901, root=str(root)).state is Probe.UNKNOWN
    bad = FakeCtx({lo.ATTEMPT_META_KEY: "garbage"})
    assert lo.new_attempt_dir(bad, 42, 901, root=str(root)).state is Probe.UNKNOWN
    assert bad.writes == []


def _run_rec(nonce: str, kind: str = "verify", job: object = 901) -> dict:
    return {"todo_id": 42, "job_id": job, "kind": kind, "nonce": nonce}


def test_job_run_persists_and_a_stale_context_never_reuses_an_old_nonce() -> None:
    ctx = FakeCtx()
    assert lo.job_run(ctx, 42, 901, "verify").state is Probe.ABSENT
    first = lo.job_run(ctx, 42, 901, "verify", start=True)
    assert first.value is not None
    assert ctx.db[f"{lo.RUNS_META_KEY}:verify"] == _run_rec(first.value)
    assert lo.job_run(ctx, 42, 901, "verify").value == first.value
    # a stale snapshot that still holds an OLDER run's nonce reads the record
    stale = _stale(ctx, {**ctx.meta, f"{lo.RUNS_META_KEY}:verify": _run_rec("a" * 32)})
    assert lo.job_run(stale, 42, 901, "verify").value == first.value
    # start=True replaces that kind's previous, one key; the others stay
    assert lo.job_run(ctx, 42, 901, "deselect", start=True).value is not None
    second = lo.job_run(stale, 42, 901, "verify", start=True)
    assert second.value is not None and second.value != first.value
    assert lo.job_run(ctx, 42, 901, "verify").value == second.value
    assert lo.job_run(ctx, 42, 901, "deselect").state is Probe.PRESENT


def test_job_run_start_never_touches_another_kind_even_a_malformed_one() -> None:
    # codex B4: the old start rewrote the whole map and dropped a malformed
    # sibling; each kind is its own key now
    ctx = FakeCtx({f"{lo.RUNS_META_KEY}:deselect": "garbage"})
    assert lo.job_run(ctx, 42, 901, "verify", start=True).state is Probe.PRESENT
    assert ctx.db[f"{lo.RUNS_META_KEY}:deselect"] == "garbage"
    assert lo.job_run(ctx, 42, 901, "deselect").state is Probe.UNKNOWN
    assert ctx.writes == [f"{lo.RUNS_META_KEY}:verify"]


@pytest.mark.parametrize(
    "raw",
    [
        "x",
        "a" * 32,
        _run_rec("a" * 32, job=900),
        _run_rec("a" * 32, job=True),
        _run_rec("a" * 32, kind="deselect"),
        _run_rec("short"),
    ],
)
def test_job_run_refuses_a_malformed_or_foreign_record(raw: object) -> None:
    ctx = FakeCtx({f"{lo.RUNS_META_KEY}:verify": raw})
    assert lo.job_run(ctx, 42, 901, "verify").state is Probe.UNKNOWN


def test_job_run_refuses_another_jobs_identity_and_a_bad_kind() -> None:
    ctx = FakeCtx(job=900)
    assert lo.job_run(ctx, 42, 901, "verify", start=True).state is Probe.UNKNOWN
    assert ctx.writes == []
    with pytest.raises(ValueError):
        lo.job_run(FakeCtx(), 42, 901, "../x")


# ======================= round 6 (codex + Gemini on 77cf53602): REAL races
#
# Every race runs in two (or three) PROCESSES (tests/land_owned_race_child.py)
# against the real filesystem, and the attempt races against the real test
# database through the compare-and-set port. ``hold`` stops each child at
# its journal write until the other got there too: on 77cf53602 (read, then
# an unlocked append) both pass the check; under the journal lock the second
# waits for the lock and then reads the first one's line.

job_database = _job_fixtures.job_database
_CHILD = Path(__file__).with_name("land_owned_race_child.py")
_REPO = Path(__file__).resolve().parents[1]


def _spawn(spec: dict, sync: Path, me: str, other: str) -> subprocess.Popen[str]:
    full = {"sync": str(sync), "me": me, "other": other, "start": True, **spec}
    return subprocess.Popen(
        [sys.executable, str(_CHILD), json.dumps(full)],
        cwd=_REPO,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


def _answer(proc: subprocess.Popen[str]) -> object:
    out, err = proc.communicate(timeout=90)
    assert proc.returncode == 0, err
    return json.loads(out.strip().splitlines()[-1])


def _race(tmp_path: Path, *specs: dict, hold: str | None = None) -> list:
    sync = tmp_path / f"sync-{os.urandom(4).hex()}"
    sync.mkdir()
    procs = [
        _spawn({**spec, "hold": hold}, sync, f"p{i}", f"p{1 - i}")
        for i, spec in enumerate(specs)
    ]
    return [_answer(p) for p in procs]


def _child(journal: lo.Journal, root: Path, **spec: object) -> dict:
    return {
        "dir": str(root),
        "todo": journal.attempt.todo_id,
        "job": journal.attempt.job_id,
        "nonce": journal.attempt.nonce,
        "endpoint": ENDPOINT,
        **spec,
    }


@pytest.mark.parametrize("op", ["remove_path", "delete_git_ref", "remove_docker"])
def test_race_two_cleanups_spend_one_authority(
    vdir, journal, root: Path, tmp_path: Path, op: str
) -> None:
    # codex 77cf53602 B2: _take read `holds`, then appended `done`; two
    # cleanups both passed and both acted (GONE twice: both spent it)
    owned: lo.Owned | None
    if op == "remove_path":
        owned = lo.create_file(journal, vdir, "exit", b"0\n")
        assert owned is not None
        os.unlink(root / "exit")
    elif op == "delete_git_ref":
        owned = lo.create_ref(journal, FakeGit(), "/g", "refs/heads/p", SHA_A)
    else:
        docker = FakeDocker()
        docker.objects["volume"]["v1"] = {lo.NONCE_LABEL: journal.attempt.nonce}
        owned = lo.claim_docker(journal, docker, "volume", "v1")
    assert owned is not None
    spec = _child(journal, root, op=op, obj=asdict(owned))
    got = _race(tmp_path, spec, spec, hold="done")
    assert sorted(str(g) for g in got) == ["gone", "refused"]
    assert journal.holds(owned) is Probe.ABSENT


def test_race_one_vacancy_gives_one_claim(journal, root: Path, tmp_path: Path) -> None:
    # codex 77cf53602 B2: the vacancy check and its `claimed` were apart
    project = f"precis-test-land-td42-{journal.attempt.nonce}"
    assert lo.compose_vacant(journal, FakeDocker(), project) is True
    spec = _child(journal, root, op="claim_compose", project=project)
    got = _race(tmp_path, spec, spec, hold="claimed")
    assert sorted(str(g) for g in got) == ["present", "unknown"]


def test_race_two_adoptions_write_one_adoption_point(
    journal, root: Path, tmp_path: Path
) -> None:
    # codex 77cf53602 B2 (begin at :662): two adopters both saw no begin and
    # both appended one — the second would hide what the first recorded
    spec = _child(journal, root, op="begin")
    assert _race(tmp_path, spec, spec, hold="begin") == [True, True]
    text = (root / journal.name).read_text(encoding="utf-8")
    assert text.count('"type": "begin"') == 1


def test_race_two_claims_of_one_docker_object_give_one_authority(
    journal, root: Path, tmp_path: Path
) -> None:
    # codex 77cf53602 B3 / Gemini B1: repeated claims appended duplicate
    # live entries; one `done` consumed one, the other removed a LATER
    # volume of the same name
    label = {lo.NONCE_LABEL: journal.attempt.nonce}
    objects = {"volume": {"v1": dict(label)}}
    spec = _child(
        journal, root, op="claim_docker", kind="volume", ident="v1", objects=objects
    )
    assert _race(tmp_path, spec, spec, hold="docker") == [True, True]
    docker = FakeDocker()
    docker.objects["volume"]["v1"] = dict(label)
    owned = lo.OwnedDocker(
        ENDPOINT, "volume", "v1", f"{lo.NONCE_LABEL}={label[lo.NONCE_LABEL]}"
    )
    assert lo.remove_docker(journal, docker, owned) is Removal.REMOVED
    docker.objects["volume"]["v1"] = dict(label)  # a later volume, same name
    assert lo.remove_docker(journal, docker, owned) is Removal.REFUSED
    assert "v1" in docker.objects["volume"]


def test_race_a_claimed_worktree_has_one_removal_authority(
    real_git, tmp_path: Path, attempt
) -> None:
    # codex 77cf53602 B3 / Gemini B1: claim_worktree kept the tree's path
    # entry live; a second process removed the tree through it
    hub, sha, trees = _worktree_rig(real_git, tmp_path)
    vd = lo.VerifiedDir.open_root(str(trees)).value
    assert vd is not None
    with vd:
        journal = lo.Journal(vd, attempt)
        tree = lo.make_dir(journal, vd, "pr-73")
        assert tree is not None
        path = f"{trees}/pr-73"
        assert (
            real_git.run(hub, ["worktree", "add", "-q", "--detach", path, sha], 30).rc
            == 0
        )
        admin = lo.VerifiedDir.open_root(f"{hub}/worktrees").value
        assert admin is not None
        with admin:
            owned = lo.claim_worktree(journal, vd, tree, admin)
            assert owned is not None
            # a repeated claim is the same authority, recording nothing
            lines = (trees / journal.name).read_text(encoding="utf-8").count("\n")
            assert lo.claim_worktree(journal, vd, tree, admin) == owned
            assert (trees / journal.name).read_text(encoding="utf-8").count(
                "\n"
            ) == lines
    base = _child(journal, trees)
    got = _race(
        tmp_path,
        {**base, "op": "remove_path", "obj": asdict(tree)},
        {
            **base,
            "op": "remove_worktree",
            "obj": asdict(owned),
            "admin": f"{hub}/worktrees",
        },
    )
    assert got == ["refused", "removed"]
    assert not os.path.lexists(path) and not os.path.lexists(f"{hub}/worktrees/pr-73")


def _run_in(db: _job_fixtures._Database) -> int:
    with db.connect() as conn:
        number, created = jobrun.put(conn, "example", "lane", "writer")
        conn.commit()
    assert created
    return number


class _ReadBack:
    """A fresh claim of the job: its snapshot IS the committed record (so an
    old head that reads the snapshot sees what was written)."""

    def __init__(self, db: _job_fixtures._Database, run: int) -> None:
        self.ref_id = run
        self.db = db
        self.meta = {"params": {"todo_id": 42}, **(self.meta_now() or {})}

    def meta_now(self) -> dict | None:
        with self.db.connect() as conn:
            got = jobrun.get(conn, self.ref_id)
        return None if got is None else {"params": {"todo_id": 42}, **(got.data or {})}

    def cas_meta(self, key: str, expected: object, new: object) -> bool:
        raise AssertionError("a read-back never writes")


def test_race_two_launches_of_one_job_end_with_one_attempt(
    job_database, root: Path, tmp_path: Path, monkeypatch
) -> None:
    # codex 77cf53602 B1 / Gemini B2: both read ABSENT, minted two nonces,
    # wrote unconditionally and made two run dirs
    run = _run_in(job_database)
    spec = {
        "op": "new_attempt_dir",
        "db": job_database.address,
        "run": run,
        "todo": 42,
        "root": str(root),
    }
    got = _race(tmp_path, spec, spec)
    assert got[0] is not None and got[0] == got[1]
    assert [p.name for p in (root / "td42").iterdir() if p.is_dir()] == [got[0]]
    back = lo.job_attempt(_ReadBack(job_database, run), 42, run)
    assert back.value is not None and back.value.nonce == got[0]


def test_race_two_kinds_of_run_both_persist(job_database, tmp_path: Path) -> None:
    # codex 77cf53602 B4: job_run(start=True) rewrote the whole land_runs map
    # from a snapshot; two kinds started together lost one
    run = _run_in(job_database)
    base = {"op": "job_run", "db": job_database.address, "run": run, "todo": 42}
    got = _race(tmp_path, {**base, "kind": "verify"}, {**base, "kind": "deselect"})
    assert all(isinstance(g, str) for g in got)
    back = _ReadBack(job_database, run)
    assert lo.job_run(back, 42, run, "verify").value == got[0]
    assert lo.job_run(back, 42, run, "deselect").value == got[1]


def test_race_a_persistent_dir_never_comes_from_an_attempt(
    vdir, journal, root: Path, tmp_path: Path
) -> None:
    # codex 77cf53602 B6: ensure_dir took a make_dir directory as persistent,
    # and a journalled ancestor removed a persistent directory recursively
    made = lo.make_dir(journal, vdir, "d")
    assert made is not None
    other = _child(journal, root, op="ensure_dir", name="d")
    sync = tmp_path / "sync-b6"
    sync.mkdir()
    assert _answer(_spawn({**other, "start": False}, sync, "a", "b")) == "unknown"
    # codex bda7b80e1 #1 (rule-C ruling): BY CONSTRUCTION a persistent dir's
    # parent is the root or a persistent dir — never an attempt's tree, so a
    # cleanup racing a late ensure_dir inside it has nothing to delete
    tree = lo.make_dir(journal, vdir, "t")
    assert tree is not None
    got = _race(
        tmp_path,
        _child(journal, root, op="ensure_dir", name="keep", sub="t"),
        # the cleanup starts once the other process holds its handle on t
        _child(journal, root, op="remove_path", obj=asdict(tree), delay=0.5),
    )
    assert got == ["unknown", "removed"]
    assert not (root / "t").exists()


@pytest.mark.parametrize("mode", [0o755, 0o777])
def test_race_the_hub_fetch_uses_the_verified_directory(
    real_git, tmp_path: Path, attempt, mode: int
) -> None:
    # codex 77cf53602 B5: the hub was checked by a following stat and the
    # fetch used the original pathname; another process replaced an
    # ancestor in between and the fetch wrote into another repository
    base = tmp_path.resolve()
    origin = str(base / "origin.git")
    anc = base / "anc"
    anc.mkdir()
    hub = str(anc / "hub.git")
    decoy_parent = base / "decoy"
    decoy_parent.mkdir()
    decoy = str(decoy_parent / "hub.git")
    for gd in (origin, hub, decoy):
        assert real_git.run(gd, ["init", "--bare", "-q", gd], 10).rc == 0
    anc.chmod(mode)
    tip = _commit(real_git, origin, "tip")
    assert real_git.run(origin, ["update-ref", "refs/heads/slice/42", tip], 10).rc == 0
    ops_root = base / "ops"
    ops_root.mkdir(mode=0o700)
    trigger, done = base / "trigger", base / "done"
    sync = base / "sync-b5"
    sync.mkdir()
    swapper = _spawn(
        {
            "op": "swap",
            "start": False,
            "wait": 8,
            "trigger": str(trigger),
            "done": str(done),
            "anc": str(anc),
            "decoy": str(decoy_parent),
        },
        sync,
        "s",
        "x",
    )

    class Triggering:
        """Starts the swap at the first git call, then waits for it."""

        def run(
            self, git_dir: str, args: Sequence[str], timeout: float
        ) -> lo.GitResult:
            if not trigger.exists():
                trigger.touch()
                for _ in range(2000):
                    if done.exists():
                        break
                    threading.Event().wait(0.005)
            return real_git.run(git_dir, args, timeout)

    plain = Triggering()
    vd = lo.VerifiedDir.open_root(str(ops_root)).value
    assert vd is not None
    try:
        with vd:
            journal = lo.Journal(vd, attempt)
            got = lo.fetch_via_ops(
                journal,
                plain,
                plain,
                vd,
                hub,
                origin,
                "refs/heads/slice/42",
                expect=tip,
            )
    finally:
        trigger.touch()
        _answer(swapper)
    assert got.state is Probe.UNKNOWN
    assert not os.path.exists(f"{decoy}/FETCH_HEAD")


# ------------------------------------------- round 6: the rest, sequential


def test_every_adoption_ensures_its_marker_in_that_journal(
    here, vdir, root: Path
) -> None:
    # codex 77cf53602 should-fix 7: an equal persisted attempt skipped the
    # adoption marker without looking at THIS journal
    _run_dir(root)
    same = lo.Attempt(42, 901, INTENT)
    ctx = _submit_ctx(
        **{lo.ATTEMPT_META_KEY: {"todo_id": 42, "job_id": 901, "nonce": INTENT}}
    )
    (root / "elsewhere").mkdir(mode=0o700)
    other = vdir.open_dir("elsewhere").value
    assert other is not None
    with other:
        before = lo.create_file(lo.Journal(other, same), other, "made-before", b"x")
        assert before is not None
        got = _adopt(ctx, root, other)
        assert got.value == same
        journal = lo.Journal(other, same)
        assert (root / "elsewhere" / journal.name).read_text(encoding="utf-8").count(
            '"begin"'
        ) == 1
        assert journal.holds(before) is Probe.ABSENT  # nothing retroactive
        after = lo.create_file(journal, other, "made-after", b"y")
        assert after is not None
        assert _adopt(ctx, root, other).value == same  # again: no second marker
        assert journal.holds(after) is Probe.PRESENT


def test_a_journal_transition_refuses_without_a_lock(
    vdir, journal, root: Path, monkeypatch
) -> None:
    # rule (2): a filesystem without flock REFUSES, never proceeds unlocked
    import fcntl

    def no_lock(fd: int, op: int) -> None:
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(fcntl, "flock", no_lock)
    assert lo.create_file(journal, vdir, "made", b"x") is None
    assert not (root / "made").exists()
    assert lo.make_dir(journal, vdir, "made-dir") is None
    assert not (root / "made-dir").exists()


def test_a_journal_lock_held_elsewhere_refuses_after_its_bound(
    vdir, journal, root: Path, monkeypatch
) -> None:
    import fcntl

    owned = lo.create_file(journal, vdir, "exit", b"0\n")
    assert owned is not None
    monkeypatch.setattr(lo, "LOCK_SECONDS", 0.2, raising=False)
    fd = os.open(root / journal.name, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another holder
        assert lo.remove_path(journal, vdir, owned) is Removal.REFUSED
        assert (root / "exit").exists()
    finally:
        os.close(fd)
    assert lo.remove_path(journal, vdir, owned) is Removal.REMOVED


def test_restart_needs_the_old_attempts_journal_closed(vdir, root: Path) -> None:
    ctx = FakeCtx()
    first = lo.job_attempt(ctx, 42, 901, start=True).value
    assert first is not None
    journal = lo.Journal(vdir, first)
    made = lo.create_file(journal, vdir, "exit", b"0\n")
    assert made is not None
    # open: something is live — no close, no restart
    assert lo.close_journal(journal) is False
    assert lo.restart_attempt(ctx, 42, 901, journal_dir=vdir).state is Probe.UNKNOWN
    assert lo.remove_path(journal, vdir, made) is Removal.REMOVED
    assert lo.close_journal(journal) is True
    assert lo.create_file(journal, vdir, "late", b"x") is None  # closed: no more
    fresh = lo.restart_attempt(ctx, 42, 901, journal_dir=vdir)
    assert fresh.value is not None and fresh.value != first
    assert lo.job_attempt(_stale(ctx), 42, 901).value == fresh.value
    # the NEW attempt's journal is not closed: no further restart
    assert lo.restart_attempt(ctx, 42, 901, journal_dir=vdir).state is Probe.UNKNOWN
    assert (
        lo.restart_attempt(FakeCtx(), 42, 901, journal_dir=vdir).state is Probe.ABSENT
    )
    other = FakeCtx(job=900)
    assert lo.restart_attempt(other, 42, 901, journal_dir=vdir).state is Probe.UNKNOWN


def test_a_lost_compare_and_set_returns_the_winner(monkeypatch) -> None:
    ctx = FakeCtx()
    winner = lo.Attempt.new(42, 901)
    real = ctx.cas_meta

    def lose(key: str, expected: object, new: object) -> bool:
        # another process wrote first
        ctx.db[key] = {"todo_id": 42, "job_id": 901, "nonce": winner.nonce}
        return real(key, expected, new)

    monkeypatch.setattr(ctx, "cas_meta", lose)
    assert lo.job_attempt(ctx, 42, 901, start=True).value == winner


def test_open_dir_of_itself_is_held_to_the_below_root_rule(
    tmp_path: Path, monkeypatch
) -> None:
    # Gemini 77cf53602 #3: open_dir("") skipped _trusted_st on a 1777 root
    base = tmp_path.resolve()
    host = HostShape(base, monkeypatch)
    ops = host.mkdir(base / "tmp" / "precis-slice-ops", 0, 0o1777)
    host.set(base / "tmp", 0, 0o1777)
    got = lo.VerifiedDir.open_root(str(ops), uid=WORKER)
    assert got.value is not None
    with got.value as root:
        assert root.open_dir("").state is Probe.UNKNOWN
    worker = host.mkdir(base / "mine", WORKER, 0o700)
    got = lo.VerifiedDir.open_root(str(worker), uid=WORKER)
    assert got.value is not None
    with got.value as mine:
        same = mine.open_dir("")
        assert same.state is Probe.PRESENT and same.value is not None
        same.value.close()


def test_check_root_lists_a_squatted_link_as_untrusted(
    root: Path, tmp_path: Path, capsys
) -> None:
    # Gemini 77cf53602 #7: a symlink at land-bindings was left off the list
    (root / "land-bindings").symlink_to(tmp_path)
    assert lo.main(["--check-root", str(root)]) == 0
    assert "child land-bindings: refused: a symlink" in capsys.readouterr().out


def test_worker_pins_root_only_refuses_a_worker_owned_tool_for_real(
    tmp_path: Path, monkeypatch
) -> None:
    # Gemini 77cf53602 #6: exercise owners={0} against the real chain checks
    if os.getuid() == 0:
        pytest.skip("running as root: every file is root's")
    base = tmp_path.resolve()
    _stub(base / "trusted", "git", "exit 0\n")
    with pytest.raises(lo.Unpinned):
        lo.pin_executables(["git"], [str(base / "trusted")], owners={0})
    monkeypatch.setattr(lo, "_WORKER_EXES", {})
    monkeypatch.setattr(lo, "_WORKER_DIRS", {})
    monkeypatch.setattr(lo, "_WORKER_UNPINNED", {})
    # the real policy on this host's trusted dirs: root's, or refused
    try:
        pinned = lo.worker_pins(("git",), root_only=True)
    except lo.Unpinned:
        return  # no root-owned git in the trusted dirs here: refused, as it must be
    assert os.stat(pinned["git"]).st_uid == 0
    for d in pinned.dirs:
        assert os.stat(d).st_uid == 0


@pytest.mark.parametrize(
    "src",
    [
        "git.run(gd, ['branch', flag, name], 30)",
        "git.run(gd, ['update-ref', mode, ref, sha], 30)",
        "git.run(gd, ['push', 'origin', spec], 30)",
    ],
)
def test_ratchet_counts_dynamic_flags_after_a_literal_verb(src: str) -> None:
    # Gemini 77cf53602 #5: a variable after a literal deleting-capable verb
    # may be `-d`; where the primitive is imported, it counts
    assert _port_delete_sites(ast.parse(src), True)
    assert not _port_delete_sites(
        ast.parse("git.run(gd, ['for-each-ref', ref], 30)"), True
    )


# ============ coordinator's whole-module read of 7e39d5f37 (M1, M2)


def test_race_two_record_writers_one_lands(vdir, root: Path, tmp_path: Path) -> None:
    # M1: write_record read, then renamed unconditionally — two honest
    # writers both landed and the last one won silently
    spec = {
        "op": "write_record",
        "dir": str(root),
        "todo": 42,
        "job": 901,
        "nonce": "a" * 32,
        "name": "binding.json",
    }
    got = _race(
        tmp_path,
        {**spec, "data": {"type": "rec", "w": "p0"}},
        {**spec, "data": {"type": "rec", "w": "p1"}},
        hold="rec",
    )
    assert sorted(got) == [False, True]
    winner = f"p{got.index(True)}"
    stored = lo.read_record(vdir, "binding.json")
    assert stored.value == {"type": "rec", "w": winner}


def test_a_record_made_unknown_before_the_rename_is_not_replaced(
    vdir, root: Path, monkeypatch
) -> None:
    # M1: the last read is the step right before the rename
    real = lo.VerifiedDir.stat_entry

    def corrupt_then_stat(self: lo.VerifiedDir, name: str) -> Found[os.stat_result]:
        if name.endswith(".tmp"):
            (root / "binding.json").write_text(
                "{not json", encoding="utf-8"
            )  # another writer's mess
        return real(self, name)

    monkeypatch.setattr(lo.VerifiedDir, "stat_entry", corrupt_then_stat)
    assert lo.write_record(vdir, "binding.json", {"tree": "/t"}) is False
    assert (root / "binding.json").read_text(encoding="utf-8") == "{not json"
    assert not [p for p in root.iterdir() if p.name.endswith(".tmp")]


def test_write_record_is_a_compare_and_set_and_needs_its_lock(
    vdir, root: Path, monkeypatch
) -> None:
    assert lo.write_record(vdir, "b.json", {"n": 1})
    assert lo.write_record(vdir, "b.json", {"n": 2}) is False  # not absent now
    assert lo.write_record(vdir, "b.json", {"n": 2}, expect={"n": 9}) is False
    assert lo.write_record(vdir, "b.json", {"n": 2}, expect={"n": True}) is False
    assert lo.write_record(vdir, "b.json", {"n": 2}, expect={"n": 1})
    assert lo.read_record(vdir, "b.json").value == {"n": 2}
    import fcntl

    def no_lock(fd: int, op: int) -> None:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(fcntl, "flock", no_lock)
    assert lo.write_record(vdir, "b.json", {"n": 3}, expect={"n": 2}) is False
    assert lo.read_record(vdir, "b.json").value == {"n": 2}


@pytest.mark.parametrize(
    "raw",
    [
        "garbage",
        {"todo_id": 42, "job_id": 901, "kind": "verify"},
        _run_rec("a" * 32, job=900),
        _run_rec("a" * 32, kind="deselect"),
        _run_rec("a" * 32, job=True),
        _run_rec("short"),
    ],
    ids=["not-object", "no-nonce", "other-job", "other-kind", "bool-id", "bad-nonce"],
)
def test_job_run_start_never_overwrites_an_unknown_record(raw: object) -> None:
    # M2: start compare-and-set from WHATEVER was stored, replacing a
    # malformed or foreign record; it refuses as job_attempt does
    key = f"{lo.RUNS_META_KEY}:verify"
    ctx = FakeCtx({key: raw})
    assert lo.job_run(ctx, 42, 901, "verify", start=True).state is Probe.UNKNOWN
    assert ctx.db[key] == raw and ctx.writes == []


# ============ rule-C round (codex bda7b80e1, five BLOCKING)


def test_ensure_dir_parent_is_the_root_or_a_persistent_dir(
    vdir, journal, root: Path
) -> None:
    # codex bda7b80e1 #1: inside a make_dir dir it refuses; at the root and
    # inside a persistent dir it works (the existing call sites' shapes)
    made = lo.make_dir(journal, vdir, "tree")
    assert made is not None
    inside = vdir.open_dir("tree").value
    assert inside is not None
    with inside:
        assert lo.ensure_dir(inside, "keep").state is Probe.UNKNOWN
    assert not (root / "tree" / "keep").exists()
    # a plain (unmarked) subdirectory is not a persistent parent either
    (root / "plain").mkdir(mode=0o700)
    plain = vdir.open_dir("plain").value
    assert plain is not None
    with plain:
        assert lo.ensure_dir(plain, "keep").state is Probe.UNKNOWN
    # td<todo> at the root, verify-runs in it; the harness root and a slot
    for parent_name, child_name in (
        ("td42", "verify-runs"),
        ("land-harness", "slot-1"),
    ):
        top = lo.ensure_dir(vdir, parent_name)
        assert top.state is Probe.PRESENT and top.value is not None
        with top.value as persistent:
            inner = lo.ensure_dir(persistent, child_name)
            assert inner.state is Probe.PRESENT and inner.value is not None
            inner.value.close()
        assert (root / parent_name / child_name / lo.PERSISTENT_MARK).is_file()
    # create_attempt_dir / new_attempt_dir still make td<todo> at the root
    got = lo.new_attempt_dir(FakeCtx(), 42, 901, root=str(root))
    assert got.state is Probe.PRESENT and got.value is not None
    got.value[1].close()


def test_race_a_stale_docker_claim_never_resurrects_a_consumed_authority(
    journal, root: Path, tmp_path: Path
) -> None:
    # codex bda7b80e1 #2 / Gemini follow-up 3a: the claim's listing ran
    # before the lock; a removal consumed the authority meanwhile and the
    # claim recorded it again, so a LATER volume of that name was removable
    label = {lo.NONCE_LABEL: journal.attempt.nonce}
    docker = FakeDocker()
    docker.objects["volume"]["v1"] = dict(label)
    owned = lo.claim_docker(journal, docker, "volume", "v1")
    assert owned is not None
    base = _child(journal, root, objects={"volume": {"v1": dict(label)}})
    got = _race(
        tmp_path,
        # the claimant's listing answers, then it is slow to record
        {
            **base,
            "op": "claim_docker",
            "kind": "volume",
            "ident": "v1",
            "ls_delay": 1.0,
        },
        # meanwhile another call removes the volume (consumes the authority)
        {**base, "op": "remove_docker", "obj": asdict(owned), "delay": 0.3},
    )
    assert got[1] == "removed"
    assert journal.holds(owned) is Probe.ABSENT
    docker.objects["volume"]["v1"] = dict(label)  # a later volume, same name
    assert lo.remove_docker(journal, docker, owned) is Removal.REFUSED
    assert "v1" in docker.objects["volume"]
    # and a claim of an object this attempt already consumed is refused
    assert lo.claim_docker(journal, docker, "volume", "v1") is None


def test_race_no_caller_takes_a_directory_its_creator_undoes(
    vdir, journal, root: Path, tmp_path: Path
) -> None:
    # codex bda7b80e1 #3: _mkdir released the registry lock before the
    # journal record; a second caller saw EEXIST, took the directory, and
    # the creator (journal lock not taken in time) then removed it
    (root / journal.name).touch(mode=0o600)
    import fcntl

    fd = os.open(root / journal.name, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # j901's journal is busy
        nonce = journal.attempt.nonce
        got = _race(
            tmp_path,
            _child(journal, root, op="make_dir", name=nonce, lock_seconds=1.5),
            {**_child(journal, root, op="run_dir", delay=0.4), "job": 902},
        )
    finally:
        os.close(fd)
    assert got[0] is None  # the creator could not journal it: undone
    assert got[1] is not None
    # what the second caller reported PRESENT still exists, as that inode
    assert os.lstat(root / nonce).st_ino == got[1]


def test_the_lock_order_is_registry_then_journal_never_the_reverse() -> None:
    # codex bda7b80e1 #3: the order is stated and no path takes the journal
    # lock and then a registry or record lock
    path = _SRC / "precis" / "workers" / "land_owned.py"
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text)
    assert "LOCK ORDER: a directory registry, then a journal" in text
    funcs = {
        n.name: n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    journal_cls = next(
        n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "Journal"
    )
    names = {n.id for n in ast.walk(journal_cls) if isinstance(n, ast.Name)}
    attrs = {n.attr for n in ast.walk(journal_cls) if isinstance(n, ast.Attribute)}
    # no journal transition reaches a registry or a record lock
    assert not ({"DIRS_REGISTRY", "_mkdir", "make_dir", "ensure_dir", "write_record",
                 "_record_lock"} & (names | attrs))  # fmt: skip
    # the registry is locked only by _mkdir and ensure_dir; in _mkdir the
    # journal record sits INSIDE the registry lock's with-block
    users = {
        name
        for name, fn in funcs.items()
        if any(
            isinstance(n, ast.Name) and n.id == "DIRS_REGISTRY" for n in ast.walk(fn)
        )
    }
    # (+ _open_published from the closing round: it only opens, never journals)
    assert users <= {"_mkdir", "ensure_dir", "_open_published"}
    assert {"_mkdir", "ensure_dir"} <= users
    with_reg = next(n for n in ast.walk(funcs["_mkdir"]) if isinstance(n, ast.With))
    assert any(
        isinstance(n, ast.Attribute) and n.attr == "_record" for n in ast.walk(with_reg)
    )
    # ensure_dir's registry step calls no journal transition; write_record
    # holds only its sidecar
    for name in sorted(
        {"ensure_dir", "write_record", "_persistent_why", "_record_is"}
        | ({"_open_published"} & set(funcs))
    ):
        called = {n.attr for n in ast.walk(funcs[name]) if isinstance(n, ast.Attribute)}
        assert not ({"_record", "_take", "_begin", "_txn", "_claim_vacancy"} & called)


def test_a_journal_append_never_passes_its_read_limit(
    vdir, journal, root: Path, monkeypatch
) -> None:
    # codex bda7b80e1 #4: an append past the read limit made the journal
    # UNKNOWN for every object recorded before
    monkeypatch.setattr(lo.Journal, "MAX_BYTES", 2048)
    first = lo.create_file(journal, vdir, "f0", b"x")
    assert first is not None
    made = 1
    while made < 100:
        if lo.create_file(journal, vdir, f"f{made}", b"x") is None:
            break
        made += 1
    assert made < 100, "the limit was never reached"
    assert os.path.getsize(root / journal.name) <= 2048
    assert not (root / f"f{made}").exists()  # refused, and undone
    assert journal.entries().state is Probe.PRESENT
    assert journal.holds(first) is Probe.PRESENT


def test_write_record_refuses_a_payload_its_reader_would_refuse(
    vdir, root: Path
) -> None:
    # codex bda7b80e1 #5: an oversized replace returned True and left a
    # record every later read answers UNKNOWN for
    assert lo.write_record(vdir, "binding.json", {"tree": "/t"})
    big = {"tree": "/t", "pad": "x" * 70000}
    assert lo.write_record(vdir, "binding.json", big, expect={"tree": "/t"}) is False
    assert lo.read_record(vdir, "binding.json").value == {"tree": "/t"}
    assert not [p for p in root.iterdir() if p.name.endswith(".tmp")]
    assert lo.write_record(vdir, "binding.json", {"tree": "/u"}, expect={"tree": "/t"})


# ============ rule-C CLOSING round (codex 5f9881316 items 2, 3, 5)


def test_a_live_claim_is_proved_again_before_it_is_handed_back(journal) -> None:
    # codex 5f9881316 #2: a repeated claim returned the live entry before
    # its proof ran — an object relabelled, or a daemon down, still "ours"
    nonce = journal.attempt.nonce
    docker = FakeDocker()
    docker.objects["volume"]["v1"] = {lo.NONCE_LABEL: nonce}
    owned = lo.claim_docker(journal, docker, "volume", "v1")
    assert owned is not None
    docker.broken.add("volume")  # the daemon cannot be asked
    assert lo.claim_docker(journal, docker, "volume", "v1") is None
    docker.broken.clear()
    docker.objects["volume"]["v1"] = {lo.NONCE_LABEL: "e" * 32}  # relabelled
    assert lo.claim_docker(journal, docker, "volume", "v1") is None
    docker.objects["volume"]["v1"] = {lo.NONCE_LABEL: nonce}
    assert lo.claim_docker(journal, docker, "volume", "v1") == owned
    assert _held(journal) == [owned]  # still one authority


def test_race_an_adopter_never_holds_a_directory_its_creator_undoes(
    vdir, journal, root: Path, tmp_path: Path
) -> None:
    # codex 5f9881316 #3: the creator's mkdir is done, its journal append is
    # pending (here: its journal is busy, so it gives up and undoes); the
    # adopter opened the directory without the registry lock and answered
    # PRESENT for a directory that was then removed
    (root / "td42").mkdir(mode=0o700)
    jpath = root / "td42" / journal.name
    jpath.touch(mode=0o600)
    import fcntl

    nonce = journal.attempt.nonce
    fd = os.open(jpath, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the creator's journal is busy
        got = _race(
            tmp_path,
            _child(
                journal, root, op="make_dir", name=nonce, sub="td42", lock_seconds=1.5
            ),
            {**_child(journal, root, op="adopt", delay=0.4), "job": 902},
        )
    finally:
        os.close(fd)
    assert got[0] is None  # the creator could not journal it: undone
    assert not (root / "td42" / nonce).exists()
    assert got[1] != "present"  # the adopter never answered for a removed dir


def test_only_the_configured_ops_root_grants_persistent_dirs(
    vdir, journal, root: Path
) -> None:
    # codex 5f9881316 #5: _still/_worker_repo/open_parent/open_attempt
    # reopen trusted chains through open_root, which set is_root on any of
    # them — even an attempt's own ops-* directory
    made = lo.make_dir(journal, vdir, "ops-1")
    assert made is not None
    reopened = lo.VerifiedDir.open_root(str(root / "ops-1"))
    assert reopened.value is not None
    with reopened.value as again:
        assert again.is_root is False
        assert lo.ensure_dir(again, "keep").state is Probe.UNKNOWN
    assert not (root / "ops-1" / "keep").exists()


#: The ONLY places allowed to open the configured ops root with the root
#: authority (codex 5f9881316 #5; coordinator micro-round on ca24bbe63).
_OPS_ROOT_SITES = {
    "precis/workers/land_owned.py::create_attempt_dir",
    "precis/workers/land_owned.py::new_attempt_dir",
    "precis/workers/land_owned.py::ensure_ops_child",
}


def _grants_root(call: ast.Call) -> bool:
    """An ``open_root`` call that may grant the root authority: any
    ``ops_root=`` but a literal ``False``, or forwarded ``**kwargs``."""
    for k in call.keywords:
        if k.arg is None:  # **kwargs: cannot be checked, so it counts
            return True
        if k.arg == "ops_root" and not (
            isinstance(k.value, ast.Constant) and k.value.value is False
        ):
            return True
    return False


def _ops_root_sites(tree: ast.AST, rel: str) -> set[str]:
    """Every ``open_root`` call that may grant the root authority, named by
    its enclosing function (sync or async; ``<module>`` at module level,
    a class body counts as module level)."""
    sites: set[str] = set()

    def visit(node: ast.AST, where: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = where
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                inner = child.name
            if (
                isinstance(child, ast.Call)
                and (
                    (
                        isinstance(child.func, ast.Attribute)
                        and child.func.attr == "open_root"
                    )
                    or (
                        isinstance(child.func, ast.Name)
                        and child.func.id == "open_root"
                    )
                )
                and _grants_root(child)
            ):
                sites.add(f"{rel}::{where}")
            visit(child, inner)

    visit(tree, "<module>")
    return sites


def test_the_ops_root_call_sites_are_exactly_the_three_allowed() -> None:
    # codex 5f9881316 #5 + Gemini ca24bbe63 follow-up: sync, async and
    # module-level calls, forwarded **kwargs and a variable all count
    sites: set[str] = set()
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC).as_posix()
        sites |= _ops_root_sites(ast.parse(path.read_text(encoding="utf-8")), rel)
    assert sites == _OPS_ROOT_SITES


@pytest.mark.parametrize(
    "src,where",
    [
        ("async def f(p):\n    VerifiedDir.open_root(p, ops_root=True)\n", "f"),
        ("VerifiedDir.open_root('/r', ops_root=True)\n", "<module>"),
        ("def g(p, **kw):\n    VerifiedDir.open_root(p, **kw)\n", "g"),
        ("def h(p, grant):\n    VerifiedDir.open_root(p, ops_root=grant)\n", "h"),
        ("def i(p):\n    open_root(p, ops_root=1)\n", "i"),
        ("class C:\n    X = VerifiedDir.open_root('/r', ops_root=True)\n", "<module>"),
    ],
)
def test_the_ops_root_scanner_catches_every_shape(src: str, where: str) -> None:
    assert _ops_root_sites(ast.parse(src), "m.py") == {f"m.py::{where}"}


@pytest.mark.parametrize(
    "src",
    [
        "def f(p):\n    VerifiedDir.open_root(p)\n",
        "def f(p):\n    VerifiedDir.open_root(p, ops_root=False)\n",
        "def f(p):\n    VerifiedDir.open_root(p, uid=1)\n",
    ],
)
def test_the_ops_root_scanner_passes_a_plain_open(src: str) -> None:
    assert _ops_root_sites(ast.parse(src), "m.py") == set()


def _first_use(root: Path, name: str) -> Found[lo.VerifiedDir]:
    """The adopter's call pattern for a persistent dir in the configured
    ops root: the canonical root resolved once, then the child ensured.
    (ca24bbe63 had no ensure_ops_child: its adopters reopened the root and
    called ensure_dir — the pattern that answered UNKNOWN.)"""
    canon = lo.canonical_root(str(root))
    assert canon.value is not None
    if hasattr(lo, "ensure_ops_child"):
        return lo.ensure_ops_child(canon.value, name)
    top = lo.VerifiedDir.open_root(canon.value)
    assert top.value is not None
    with top.value as base:
        return lo.ensure_dir(base, name)


@pytest.mark.parametrize("name", ["land-envs", "land-harness", "verify-runs", "td42"])
def test_first_use_of_a_persistent_ops_child_on_a_fresh_root(
    tmp_path: Path, name: str
) -> None:
    # codex ca24bbe63 #1: on a FRESH configured ops root (no mark, no
    # fixture grant) the adopter's first ensure answered UNKNOWN
    fresh = tmp_path.resolve() / "fresh-ops"
    fresh.mkdir(mode=0o700)
    got = _first_use(fresh, name)
    assert got.state is Probe.PRESENT and got.value is not None, got.why
    with got.value as child:
        assert child.is_root is False  # only the child's handle comes back
        assert (fresh / name / lo.PERSISTENT_MARK).is_file()
        # and a slot inside it (land-envs/<slot>, land-harness/<slot>, …)
        slot = lo.ensure_dir(child, "slot-1")
        assert slot.state is Probe.PRESENT and slot.value is not None
        slot.value.close()
    again = _first_use(fresh, name)  # idempotent
    assert again.value is not None
    again.value.close()


def test_ensure_ops_child_refuses_a_reserved_or_bad_name(tmp_path: Path) -> None:
    fresh = tmp_path.resolve() / "fresh-ops"
    fresh.mkdir(mode=0o700)
    for bad in (lo.PERSISTENT_MARK, lo.DIRS_REGISTRY, "a/b", "..", ""):
        with pytest.raises(ValueError):
            lo.ensure_ops_child(str(fresh), bad)


def test_a_recursive_cleanup_keeps_an_already_marked_descendant(
    vdir, journal, root: Path
) -> None:
    # codex 5f9881316 follow-up: the scan stays the second check — a tree
    # that already holds a persistent mark (however it got there) is not
    # removed recursively
    tree = lo.make_dir(journal, vdir, "t")
    assert tree is not None
    keep = root / "t" / "deep" / "keep"
    keep.mkdir(parents=True, mode=0o700)
    (keep / lo.PERSISTENT_MARK).write_text("", encoding="utf-8")
    assert lo.remove_path(journal, vdir, tree) is Removal.REFUSED
    assert keep.is_dir()
