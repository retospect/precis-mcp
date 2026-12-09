"""scripts/lib/land_notify.py — scripts/ship's post-land status writes.

gr541800 / td541978: after the CAS push, the handles ending the squash
subject move — each gripe gets ``resolved: <sha> (main, release pending)``
+ STATUS:verify in one put, each todo a ``landed: <sha>`` comment then
STATUS:done. Pinned here: the subject parser, the exact prod-precis argv,
and that a refused or crashing prod call never fails (exit 0, one line).
gr543833: a fault retries once at double the timeout; every handle's calls
are journaled to the pending dir before they run (kill-safe) and deleted
once posted; ``replay`` drains the dir. gr544215: a failed call's full
stderr lands on the pending note's ``failure`` key — the console shows
``_tail`` only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

from tests._script import load_script

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "lib" / "land_notify.py"
SHA = "0123456789abcdef0123456789abcdef01234567"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX-only: execs a fake CLI"
)


@pytest.fixture(scope="module")
def mod() -> ModuleType:
    return load_script("land_notify", SCRIPT)


@pytest.mark.parametrize(
    ("subject", "want"),
    [
        ("feat(x): y (gr12)", [("gripe", 12)]),
        ("feat(x): y (gr1, td2)", [("gripe", 1), ("todo", 2)]),
        ("feat(x): y (td9 gr8 td9)", [("todo", 9), ("gripe", 8)]),
        ("feat(x): y (gr541800, td541978)  ", [("gripe", 541800), ("todo", 541978)]),
        # ``refs grN`` — the partial form (gr547015) — still a gripe
        # handle; its partiality is what partial_gripes reports.
        ("feat(x): y (gr1, refs gr2)", [("gripe", 1), ("gripe", 2)]),
        ("feat(x): y (refs gr3)", [("gripe", 3)]),
        # ``part grN`` — the same partial form (gr686283).
        ("feat(x): y (gr1, part gr2)", [("gripe", 1), ("gripe", 2)]),
        ("feat(x): y (part gr3, td4)", [("gripe", 3), ("todo", 4)]),
        # Mentions that are not the trailing handle list never match.
        ("feat(x): gr12 half done", []),
        ("feat(x): y (gr12) and more", []),
        ("feat(x): y (see gr12)", []),
        ("feat(x): y (refs)", []),
        ("feat(x): y", []),
    ],
)
def test_parse_handles(
    mod: ModuleType, subject: str, want: list[tuple[str, int]]
) -> None:
    assert mod.parse_handles(subject) == want


def test_partial_gripes_marks_only_refs_items(mod: ModuleType) -> None:
    assert mod.partial_gripes("feat(x): y (gr1, refs gr2, td3)") == {2}
    assert mod.partial_gripes("feat(x): y (refs gr3 refs gr4)") == {3, 4}
    assert mod.partial_gripes("feat(x): y (gr1, td2)") == set()
    # ``part grN`` (gr686283) marks the same partial.
    assert mod.partial_gripes("feat(x): y (gr1, part gr2, td3)") == {2}
    assert mod.partial_gripes("feat(x): y (refs gr3, part gr4)") == {3, 4}
    assert mod.partial_gripes("feat(x): refs gr9 in prose") == set()


def test_payloads_gripe_then_todo(mod: ModuleType) -> None:
    subject = "feat(gripe): ladder (gr7, td8)"
    plan = mod.payloads(SHA, subject)
    assert [label for label, _ in plan] == ["gr7 auto_verify", "td8 done"]
    (gripe_calls,) = [calls for label, calls in plan if label.startswith("gr7")]
    assert gripe_calls == [
        [
            "tools", "put", "--kind", "gripe", "--id", "7",
            "--text",
            f"resolved: {SHA[:9]} (main, release pending) — landed: {subject}",
            "--tags", json.dumps(["STATUS:auto_verify"]),
        ]
    ]  # fmt: skip

    (todo_calls,) = [calls for label, calls in plan if label.startswith("td8")]
    assert todo_calls == [
        ["tools", "put", "--kind", "todo", "--id", "8",
         "--text", f"landed: {SHA[:9]} — {subject}"],
        ["tools", "tag", "--kind", "todo", "--id", "8",
         "--add", json.dumps(["STATUS:done"])],
    ]  # fmt: skip


def test_payloads_partial_gripe(mod: ModuleType) -> None:
    """gr547015: ``refs grN`` is a partial fix — a ``landed (partial)``
    comment, no ``resolved:`` text and no STATUS write, so
    gripe-validate never sees a sha to auto-close on."""
    subject = "feat(x): y (gr7, refs gr8)"
    plan = mod.payloads(SHA, subject)
    assert [label for label, _ in plan] == ["gr7 auto_verify", "gr8 partial"]
    (partial_calls,) = [calls for label, calls in plan if label == "gr8 partial"]
    assert partial_calls == [
        [
            "tools", "put", "--kind", "gripe", "--id", "8",
            "--text", f"landed (partial): {SHA[:9]} — {subject}",
        ]
    ]  # fmt: skip
    assert "--tags" not in partial_calls[0]


def test_payloads_part_gripe(mod: ModuleType) -> None:
    """gr686283: ``part grN`` posts the partial comment, no STATUS write."""
    subject = "feat(x): y (gr7, part gr8)"
    plan = mod.payloads(SHA, subject)
    assert [label for label, _ in plan] == ["gr7 auto_verify", "gr8 partial"]
    (partial_calls,) = [calls for label, calls in plan if label == "gr8 partial"]
    assert partial_calls == [
        [
            "tools", "put", "--kind", "gripe", "--id", "8",
            "--text", f"landed (partial): {SHA[:9]} — {subject}",
        ]
    ]  # fmt: skip
    assert "--tags" not in partial_calls[0]


def test_payloads_skip_open_build_gripes(mod: ModuleType) -> None:
    """gr686283: a plain gripe with an open build gets no payload; a
    listed ``part``/``refs`` gripe still posts its partial note."""
    plan = mod.payloads(SHA, "feat(x): y (gr7, gr8, part gr9, td5)", open_builds={7, 9})
    assert [label for label, _ in plan] == [
        "gr8 auto_verify",
        "gr9 partial",
        "td5 done",
    ]


def _run_guarded(
    out: str, *, seen: list[list[str]]
) -> Callable[[list[str], float], subprocess.CompletedProcess[str]]:
    """A runner: the ``gripes --fix-open`` read answers ``out``; every
    other call succeeds. Each argv lands in ``seen``."""

    def run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        if "--fix-open" in cmd:
            return subprocess.CompletedProcess(cmd, 0, out, "")
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    return run


def test_notify_skips_gripe_with_open_build(mod: ModuleType) -> None:
    """gr686283: ``--fix-open`` lists gr7 — no write for it; gr8 resolves."""
    seen: list[list[str]] = []
    run = _run_guarded('{"id": 7, "builds": [685659]}\n', seen=seen)
    line = mod.notify(SHA, "x: y (gr7, gr8)", base=["cli"], run=run, timeout=1.0)
    assert seen[0] == ["cli", "gripes", "--fix-open", "--ids", "7,8"]
    writes = [c for c in seen if c[1] == "tools"]
    assert [c[c.index("--id") + 1] for c in writes] == ["8"]
    assert line == (
        f"land-notify {SHA[:9]}: gr8 auto_verify · skipped (open fix build): gr7"
    )


def test_notify_skips_every_gripe_when_all_have_open_builds(mod: ModuleType) -> None:
    seen: list[list[str]] = []
    run = _run_guarded('{"id": 7, "builds": [1]}\n', seen=seen)
    line = mod.notify(SHA, "x: y (gr7)", base=["cli"], run=run, timeout=1.0)
    assert [c[1] for c in seen] == ["gripes"]  # the read only, no write
    assert line == f"land-notify {SHA[:9]}: skipped (open fix build): gr7"


@pytest.mark.parametrize("failure", ["exit", "timeout", "garbage"])
def test_notify_resolves_when_the_guard_read_fails(
    mod: ModuleType, failure: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """gr686283: a failed, timed-out or unreadable ``--fix-open`` read
    resolves as before and logs ONE line to stderr."""
    seen: list[list[str]] = []

    def run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        if "--fix-open" in cmd:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, timeout)
            if failure == "garbage":
                return subprocess.CompletedProcess(cmd, 0, "{not json\n", "")
            return subprocess.CompletedProcess(cmd, 1, "", "no dsn")
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    line = mod.notify(SHA, "x: y (gr7)", base=["cli"], run=run, timeout=1.0)
    assert line == f"land-notify {SHA[:9]}: gr7 auto_verify"
    # The guard read, the already-noted read (nothing noted), the write.
    assert [c[1:3] for c in seen] == [
        ["gripes", "--fix-open"],
        ["gripes", "--comments-naming"],
        ["tools", "put"],
    ]
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and "resolving as before" in err


def test_notify_skips_the_guard_read_without_a_plain_gripe(mod: ModuleType) -> None:
    seen: list[list[str]] = []
    run = _run_guarded("", seen=seen)
    mod.notify(SHA, "x: y (part gr7, td8)", base=["cli"], run=run, timeout=1.0)
    assert all("--fix-open" not in c for c in seen)


def test_payloads_user_verify_kind(mod: ModuleType) -> None:
    plan = mod.payloads(SHA, "feat(x): y (gr7)", verify_kind="user")
    (gripe_calls,) = [calls for _label, calls in plan]
    assert json.loads(gripe_calls[0][gripe_calls[0].index("--tags") + 1]) == [
        "STATUS:user_verify"
    ]
    assert plan[0][0] == "gr7 user_verify"


def _no_open_builds(
    run: Callable[[list[str], float], subprocess.CompletedProcess[str]],
) -> Callable[[list[str], float], subprocess.CompletedProcess[str]]:
    """``run`` with the two pre-write reads answered and not recorded — the
    gr686283 ``gripes --fix-open`` read "nothing in flight" and the
    idempotency ``gripes --comments-naming`` read "nothing noted yet" — for
    tests of the write path."""

    def wrapped(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        if "--fix-open" in cmd or "--comments-naming" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return run(cmd, timeout)

    return wrapped


def test_notify_reports_ok_and_failed_in_one_line(mod: ModuleType) -> None:
    seen: list[list[str]] = []

    def run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        if cmd[cmd.index("--id") + 1] == "8":
            return subprocess.CompletedProcess(cmd, 3, "", "[error:BadInput] nope")
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    line = mod.notify(
        SHA, "x: y (gr7, td8)", base=["cli"], run=_no_open_builds(run), timeout=1.0
    )
    assert line == (
        f"land-notify {SHA[:9]}: gr7 auto_verify · failed: td8 (exit 3: "
        "[error:BadInput] nope)"
    )
    # The todo's failed put stops its tag: no STATUS:done without the note.
    assert [c[2] for c in seen] == ["put", "put"]
    assert all(c[0] == "cli" for c in seen)


def test_notify_survives_a_timeout(mod: ModuleType) -> None:
    def run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, timeout)

    line = mod.notify(
        SHA, "x: y (gr7)", base=["cli"], run=_no_open_builds(run), timeout=1.0
    )
    assert line.endswith("failed: gr7 (TimeoutExpired)")


def test_notify_retries_once_then_succeeds(mod: ModuleType, tmp_path: Path) -> None:
    """gr543833: a transient fault (TimeoutExpired) is retried ONCE at
    double the timeout — a momentarily dead prod must not lose the note."""
    timeouts: list[float] = []

    def run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        timeouts.append(timeout)
        if len(timeouts) == 1:
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    line = mod.notify(
        SHA,
        "x: y (gr7)",
        base=["cli"],
        run=_no_open_builds(run),
        timeout=1.0,
        pending_dir=tmp_path,
    )
    assert line == f"land-notify {SHA[:9]}: gr7 auto_verify"
    assert timeouts == [1.0, 2.0]  # first cap, then the doubled retry
    assert list(tmp_path.glob("*.json")) == []  # posted → journal deleted


def test_notify_files_pending_note_after_two_faults(
    mod: ModuleType, tmp_path: Path
) -> None:
    """Both attempts faulting leaves the exact calls on disk, named in the
    one summary line with the replay hint (gr543833)."""
    attempts: list[list[str]] = []

    def run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        attempts.append(cmd)
        raise subprocess.TimeoutExpired(cmd, timeout)

    line = mod.notify(
        SHA,
        "x: y (gr7)",
        base=["cli"],
        run=_no_open_builds(run),
        timeout=1.0,
        pending_dir=tmp_path,
    )
    assert len(attempts) == 2
    assert "failed: gr7 (TimeoutExpired)" in line
    assert f"{SHA[:9]}-gr7.json" in line
    assert "replay: scripts/ship --replay-notes" in line
    (pending,) = tmp_path.glob("*.json")
    assert pending.name == f"{SHA[:9]}-gr7.json"
    note = json.loads(pending.read_text(encoding="utf-8"))
    assert note["sha"] == SHA
    assert note["calls"] == mod.payloads(SHA, "x: y (gr7)")[0][1]


def test_pending_note_keeps_full_stderr(mod: ModuleType, tmp_path: Path) -> None:
    """gr544215: the console's one ``_tail`` line hid the refusal's
    cause — the pending note keeps the failed call's argv tail, exit
    and FULL stderr for the postmortem."""
    stderr = "[error:Internal] boom\n  next: file a gripe naming this call\n"

    def run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 3, "", stderr)

    line = mod.notify(
        SHA,
        "x: y (gr7)",
        base=["cli"],
        run=_no_open_builds(run),
        timeout=1.0,
        pending_dir=tmp_path,
    )
    # The cause, not the trailing hint (gr8888574).
    assert "failed: gr7 (exit 3: [error:Internal] boom)" in line
    (pending,) = tmp_path.glob("*.json")
    note = json.loads(pending.read_text(encoding="utf-8"))
    assert note["failure"] == {
        "call": mod.payloads(SHA, "x: y (gr7)")[0][1][0],
        "exit": 3,
        "stderr": stderr,
    }


def test_replay_posts_and_deletes(mod: ModuleType, tmp_path: Path) -> None:
    """``--replay``'s unit: each pending file's calls run through the same
    transport; the file is deleted only once they all succeeded."""
    calls = mod.payloads(SHA, "x: y (gr7, td8)")
    for label, call_list in calls:
        handle = label.split()[0]
        (tmp_path / f"{SHA[:9]}-{handle}.json").write_text(
            json.dumps(
                {
                    "sha": SHA,
                    "subject": "x: y (gr7, td8)",
                    "label": label,
                    "calls": call_list,
                }
            ),
            encoding="utf-8",
        )
    seen: list[list[str]] = []

    def run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    posted, left = mod.replay(tmp_path, base=["cli"], run=run, timeout=1.0)
    assert (posted, left) == (2, 0)
    assert list(tmp_path.glob("*.json")) == []
    # Each note: the already-noted read (nothing noted), then its writes.
    assert [c[2] for c in seen] == [
        "--comments-naming", "put",
        "--comments-naming", "put", "tag",
    ]  # fmt: skip


def test_replay_keeps_a_failed_note(mod: ModuleType, tmp_path: Path) -> None:
    (tmp_path / f"{SHA[:9]}-gr7.json").write_text(
        json.dumps(
            {
                "sha": SHA,
                "subject": "x: y (gr7)",
                "label": "gr7 verify",
                "calls": mod.payloads(SHA, "x: y (gr7)")[0][1],
            }
        ),
        encoding="utf-8",
    )

    def run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 3, "", "refused")

    posted, left = mod.replay(
        tmp_path, base=["cli"], run=_no_open_builds(run), timeout=1.0
    )
    assert (posted, left) == (0, 1)
    pending = tmp_path / f"{SHA[:9]}-gr7.json"
    assert pending.exists()
    # The kept note carries the failed call's detail for the postmortem.
    note = json.loads(pending.read_text(encoding="utf-8"))
    assert note["failure"]["exit"] == 3
    assert note["failure"]["stderr"] == "refused"


def test_epilogue_still_reports_shipped_when_notify_died(tmp_path: Path) -> None:
    """gr543833: the incident's transcript ended on the notify — the run
    was killed mid-call, so no token and a derived ``error`` masked a real
    land. ship now writes ``SHIP_STATUS: shipped`` into the transcript the
    moment the land is reported; the epilogue prefers the log's own last
    token over the rc-derived one."""
    log = tmp_path / "dead-notify.log"
    log.write_text(
        "▶ report\n"
        "shipped — landed on main:\n"
        "012345678 fix(x): y (gr7)\n"
        "SHIP_STATUS: shipped\n"
        "gripe-note: TimeoutExpired posting on gr7 — not retried\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f'. "{REPO}/scripts/lib/quiet-log.sh"; quiet_epilogue "{log}" 137 SHIP_STATUS shipped',
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.rstrip().endswith("SHIP_STATUS: shipped"), proc.stdout


def _fake_cli(tmp_path: Path, rc: int, read_rc: int = 0) -> tuple[str, Path]:
    """A CLI that logs its argv; ``gripes`` reads exit ``read_rc`` with no
    rows (nothing in flight, nothing noted), writes exit ``rc``."""
    log = tmp_path / "calls.jsonl"
    fake = tmp_path / "fake_cli.py"
    fake.write_text(
        "import json, sys\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        f"sys.exit({read_rc} if sys.argv[1:2] == ['gripes'] else {rc})\n",
        encoding="utf-8",
    )
    return f"{sys.executable} {fake}", log


def _main(cli: str, subject: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PRECIS_LAND_NOTIFY_CLI": cli}
    env.pop("PRECIS_LAND_NOTIFY", None)
    return subprocess.run(
        # --pending-dir: journal into the test dir, not the repo's real scratch/
        [
            sys.executable,
            str(SCRIPT),
            "--sha",
            SHA,
            "--subject",
            subject,
            "--pending-dir",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
        timeout=60,
    )


def test_main_posts_through_the_cli(tmp_path: Path) -> None:
    cli, log = _fake_cli(tmp_path, 0)
    out = _main(cli, "feat(x): y (gr7, td8)", tmp_path)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == f"land-notify {SHA[:9]}: gr7 auto_verify · td8 done"
    lines = log.read_text(encoding="utf-8").splitlines()
    calls = [json.loads(line) for line in lines]
    # gr686283: the guard's read comes first, then the already-noted read
    # over every named handle, then the three writes.
    assert calls[0] == ["gripes", "--fix-open", "--ids", "7"]
    assert calls[1] == ["gripes", "--comments-naming", SHA[:9], "--ids", "7,8"]
    assert [c[:2] + c[3:4] + c[5:6] for c in calls[2:]] == [
        ["tools", "put", "gripe", "7"],
        ["tools", "put", "todo", "8"],
        ["tools", "tag", "todo", "8"],
    ]


def test_main_refusal_never_fails(tmp_path: Path) -> None:
    cli, _ = _fake_cli(tmp_path, 3)
    out = _main(cli, "feat(x): y (gr7)", tmp_path)
    assert out.returncode == 0
    assert "failed: gr7 (exit 3" in out.stdout


def test_main_without_handles_is_silent(tmp_path: Path) -> None:
    cli, log = _fake_cli(tmp_path, 0)
    out = _main(cli, "feat(x): y", tmp_path)
    assert out.returncode == 0 and out.stdout == ""
    assert not log.exists()


# ── Idempotency (coordinator ruling, 9 Dec 2026) and the cause (gr8888574) ──


class _Prod:
    """A stateful stand-in for prod-precis: puts append comments under
    their record, tags land on it, ``gripes --comments-naming`` reads the
    comments back the way the real CLI prints them."""

    def __init__(self) -> None:
        self.comments: dict[int, list[str]] = {}
        self.tags: dict[int, list[str]] = {}
        self.writes: list[list[str]] = []

    def status(self, rid: int) -> str | None:
        """The newest STATUS tag on the record (one STATUS at a time)."""
        found = [t for t in self.tags.get(rid, []) if t.startswith("STATUS:")]
        return found[-1].removeprefix("STATUS:") if found else None

    def __call__(
        self, cmd: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        args = cmd[1:]
        if args[:2] == ["gripes", "--fix-open"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if args[:2] == ["gripes", "--comments-naming"]:
            needle = args[2]
            ids = [int(i) for i in args[args.index("--ids") + 1].split(",")]
            out = "".join(
                json.dumps(
                    {
                        "id": i,
                        "comment": f"c{i}.{n}",
                        "text": text,
                        "status": self.status(i),
                    }
                )
                + "\n"
                for i in ids
                for n, text in enumerate(self.comments.get(i, []))
                if needle in text
            )
            return subprocess.CompletedProcess(cmd, 0, out, "log line\n")
        self.writes.append(args)
        rid = int(args[args.index("--id") + 1])
        if args[1] == "put":
            self.comments.setdefault(rid, []).append(args[args.index("--text") + 1])
            if "--tags" in args:
                self.tags.setdefault(rid, []).extend(
                    json.loads(args[args.index("--tags") + 1])
                )
        else:
            self.tags.setdefault(rid, []).extend(
                json.loads(args[args.index("--add") + 1])
            )
        return subprocess.CompletedProcess(cmd, 0, "ok", "")


def test_a_second_run_for_the_same_sha_changes_nothing_and_says_so(
    mod: ModuleType, tmp_path: Path
) -> None:
    prod = _Prod()
    subject = "fix(x): y (gr7, part gr9, td8)"
    first = mod.notify(
        SHA, subject, base=["cli"], run=prod, timeout=1.0, pending_dir=tmp_path
    )
    assert first == (f"land-notify {SHA[:9]}: gr7 auto_verify · gr9 partial · td8 done")
    writes, comments, tags = (
        list(prod.writes),
        {k: list(v) for k, v in prod.comments.items()},
        {k: list(v) for k, v in prod.tags.items()},
    )
    assert len(writes) == 4
    second = mod.notify(
        SHA, subject, base=["cli"], run=prod, timeout=1.0, pending_dir=tmp_path
    )
    assert prod.writes == writes  # no write at all
    assert prod.comments == comments and prod.tags == tags
    assert second == (
        f"land-notify {SHA[:9]}: already noted, unchanged: "
        "gr7 (c7.0) gr9 (c9.0) td8 (c8.0)"
    )
    assert list(tmp_path.glob("*.json")) == []
    # The user-verify pick is the same note: still unchanged.
    third = mod.notify(
        SHA, subject, base=["cli"], run=prod, timeout=1.0, verify_kind="user"
    )
    assert prod.writes == writes and "already noted, unchanged" in third


def test_a_half_done_todo_is_completed_not_skipped(
    mod: ModuleType, tmp_path: Path
) -> None:
    """Review round 1: a todo's note is two calls (comment, then tag
    STATUS:done). A run that died between them left the comment alone; a
    rerun must run the tag only — no second comment — and the run after
    that changes nothing."""
    prod = _Prod()
    prod.comments[8] = [f"landed: {SHA[:9]} — x: y (td8)"]
    prod.tags[8] = ["STATUS:open"]
    line = mod.notify(
        SHA, "x: y (td8)", base=["cli"], run=prod, timeout=1.0, pending_dir=tmp_path
    )
    assert line == f"land-notify {SHA[:9]}: td8 done (resumed)"
    assert [w[:2] for w in prod.writes] == [["tools", "tag"]]
    assert prod.comments[8] == [f"landed: {SHA[:9]} — x: y (td8)"]
    assert prod.status(8) == "done"
    assert list(tmp_path.glob("*.json")) == []
    again = mod.notify(SHA, "x: y (td8)", base=["cli"], run=prod, timeout=1.0)
    assert again == f"land-notify {SHA[:9]}: already noted, unchanged: td8 (c8.0)"
    assert len(prod.writes) == 1


def test_replay_of_a_half_done_todo_runs_only_the_tag(
    mod: ModuleType, tmp_path: Path
) -> None:
    prod = _Prod()
    prod.comments[8] = [f"landed: {SHA[:9]} — x: y (td8)"]
    ((label, calls),) = mod.payloads(SHA, "x: y (td8)")
    (tmp_path / f"{SHA[:9]}-td8.json").write_text(
        json.dumps(
            {"sha": SHA, "subject": "x: y (td8)", "label": label, "calls": calls}
        ),
        encoding="utf-8",
    )
    assert mod.replay(tmp_path, base=["cli"], run=prod, timeout=1.0) == (1, 0)
    assert [w[:2] for w in prod.writes] == [["tools", "tag"]]
    assert prod.status(8) == "done"


def test_a_gripe_whose_status_moved_on_stays_noted(mod: ModuleType) -> None:
    """A gripe's note and STATUS go in one put; once validated (done) a
    rerun must not drag it back to auto_verify."""
    prod = _Prod()
    mod.notify(SHA, "x: y (gr7)", base=["cli"], run=prod, timeout=1.0)
    prod.tags[7].append("STATUS:done")
    line = mod.notify(SHA, "x: y (gr7)", base=["cli"], run=prod, timeout=1.0)
    assert line == f"land-notify {SHA[:9]}: already noted, unchanged: gr7 (c7.0)"
    assert len(prod.writes) == 1


def test_other_notes_naming_the_sha_do_not_count(mod: ModuleType) -> None:
    """gripe-note's ``landed <sha> on main`` and a note for another sha
    are not this land note: the resolve is still written."""
    prod = _Prod()
    prod.comments[7] = [f"landed {SHA[:9]} on main", "resolved: 999999999 — other"]
    line = mod.notify(SHA, "x: y (gr7)", base=["cli"], run=prod, timeout=1.0)
    assert line == f"land-notify {SHA[:9]}: gr7 auto_verify"
    assert len(prod.writes) == 1


def test_a_failed_noted_read_posts_nothing_and_keeps_the_cause(
    mod: ModuleType, tmp_path: Path
) -> None:
    """Fail closed: posting blind could double a note. The handle stays
    journaled for replay and the line names the read's real cause."""
    prod = _Prod()
    stderr = (
        "INFO precis boot\n"
        "this database was copied to the new layout but PRECIS_CORE_KINDS "
        "does not include gripe\n"
    )

    def run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        if "--comments-naming" in cmd:
            return subprocess.CompletedProcess(cmd, 2, "", stderr)
        return prod(cmd, timeout)

    line = mod.notify(
        SHA, "x: y (gr7)", base=["cli"], run=run, timeout=1.0, pending_dir=tmp_path
    )
    assert prod.writes == []
    assert "failed: gr7 (not posted: already-noted read failed: exit 2: " in line
    assert "does not include gripe" in line
    assert f"{SHA[:9]}-gr7.json" in line


def test_replay_of_an_already_posted_note_writes_nothing(
    mod: ModuleType, tmp_path: Path
) -> None:
    prod = _Prod()
    mod.notify(SHA, "x: y (gr7)", base=["cli"], run=prod, timeout=1.0)
    ((label, calls),) = mod.payloads(SHA, "x: y (gr7)")
    pending = tmp_path / f"{SHA[:9]}-gr7.json"
    pending.write_text(
        json.dumps(
            {"sha": SHA, "subject": "x: y (gr7)", "label": label, "calls": calls}
        ),
        encoding="utf-8",
    )
    before = list(prod.writes)
    assert mod.replay(tmp_path, base=["cli"], run=prod, timeout=1.0) == (0, 0)
    assert prod.writes == before
    assert not pending.exists()


@pytest.mark.parametrize(
    ("stderr", "cause"),
    [
        (
            "[error:Unavailable] gripe is not on the new layout yet\n"
            "  next: set PRECIS_CORE_KINDS\n",
            "[error:Unavailable] gripe is not on the new layout yet",
        ),
        (
            "INFO boot\n[error:Exception] OldLayoutFrozen: copied\nINFO closed\n",
            "[error:Exception] OldLayoutFrozen: copied",
        ),
        ("plain cause\n  next: do this\n", "plain cause"),
        ("refused", "refused"),
        ("", ""),
    ],
)
def test_the_failure_text_is_the_cause_not_the_hint(
    mod: ModuleType, stderr: str, cause: str
) -> None:
    assert mod._tail(stderr) == cause


def test_dry_run_previews_with_the_reads_and_writes_nothing(tmp_path: Path) -> None:
    cli, log = _fake_cli(tmp_path, 0)
    env = {**os.environ, "PRECIS_LAND_NOTIFY_CLI": cli}
    out = subprocess.run(
        [
            sys.executable, str(SCRIPT), "--sha", SHA,
            "--subject", "feat(x): y (gr7, td8)", "--dry-run",
            "--pending-dir", str(tmp_path / "pending"),
        ],
        capture_output=True, text=True, encoding="utf-8", env=env,
        check=False, timeout=60,
    )  # fmt: skip
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == (
        f"land-notify {SHA[:9]} (dry run): would move gr7 auto_verify · td8 done"
    )
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert all(c[0] == "gripes" for c in calls)  # reads only
    assert not (tmp_path / "pending").exists()
