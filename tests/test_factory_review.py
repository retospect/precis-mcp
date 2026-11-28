"""scripts/ship --factory-review (scripts/lib/factory_review.py).

Reto 2026-11-15: a hand session's engine diff gets its other-vendor review
BEFORE it lands, through the factory's pre-land review + land path. Pinned
here with real git (a local bare origin and a clone) and a fake prod CLI —
the ``PRECIS_FACTORY_REVIEW_CLI`` seam records every call and answers the
mint with fixed node ids: the happy path (mint, push the hidden ref, resume
the paused root), each fail-closed leg (a mint failure pushes nothing; a
push or resume failure retires the plan), and the refusals that precede any
write.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from tests._script import load_script

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "lib" / "factory_review.py"
SUBJECT = "fix(plan): strictest verdict wins"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX-only: execs a fake CLI"
)

#: The fake prod CLI: logs argv, answers a plan mint with fixed node ids,
#: and fails the verb named in ``FAKE_FAIL`` (``mint`` / ``tag`` / ``delete``).
_FAKE_CLI = """\
import json, os, sys
log = os.environ["FAKE_LOG"]
argv = sys.argv[1:]
with open(log, "a", encoding="utf-8") as f:
    f.write(json.dumps(argv) + "\\n")
verb = argv[1] if len(argv) > 1 else ""
if os.environ.get("FAKE_FAIL") == {"put": "mint"}.get(verb, verb):
    print("[error:Refused] no", file=sys.stderr)
    sys.exit(3)
if verb == "put":
    print("minted plan 'hand-land': root id=100, 3 nodes")
    print("nodes: root=td100 build=td101 review=td102")
"""


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


@pytest.fixture(scope="module")
def mod() -> ModuleType:
    return load_script("factory_review", SCRIPT)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    """A bare origin on ``main``, a clone on a feature branch one commit
    ahead, and the fake CLI wired in."""
    for key, value in {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }.items():
        monkeypatch.setenv(key, value)
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    _git(clone, "checkout", "-q", "-b", "main")
    (clone / "a.txt").write_text("a", encoding="utf-8")
    _git(clone, "add", "a.txt")
    _git(clone, "commit", "-q", "-m", "chore: seed")
    _git(clone, "push", "-q", "origin", "main")
    _git(clone, "checkout", "-q", "-b", "hand/work")
    (clone / "b.txt").write_text("b", encoding="utf-8")
    _git(clone, "add", "b.txt")
    _git(clone, "commit", "-q", "-m", SUBJECT, "-m", "Body line for the reviewer.")
    cli = tmp_path / "fake_cli.py"
    cli.write_text(_FAKE_CLI, encoding="utf-8")
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("PRECIS_FACTORY_REVIEW_CLI", f"{sys.executable} {cli}")
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.delenv("FAKE_FAIL", raising=False)
    return {"origin": origin, "clone": clone, "log": log}


def _calls(world: dict[str, Path]) -> list[list[str]]:
    if not world["log"].exists():
        return []
    return [
        json.loads(line)
        for line in world["log"].read_text(encoding="utf-8").splitlines()
    ]


def _hidden(world: dict[str, Path], todo: int = 101) -> str:
    return _git(
        world["origin"], "rev-parse", "-q", "--verify", f"refs/factory/slice/{todo}"
    )


def test_happy_path_mints_pushes_the_hidden_ref_and_resumes(
    mod: ModuleType, world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    main_before = _git(world["origin"], "rev-parse", "main")
    assert mod.run_factory_review([], cwd=world["clone"]) == 0
    head = _git(world["clone"], "rev-parse", "HEAD")
    # The branch is on origin under the BUILD's id, never under refs/heads.
    assert _hidden(world) == head
    assert (
        _git(world["origin"], "for-each-ref", "--format=%(refname)", "refs/heads/")
        == "refs/heads/main"
    )
    assert _git(world["origin"], "rev-parse", "main") == main_before
    mint, resume = _calls(world)
    assert mint[:6] == ["tools", "put", "--kind", "todo", "--mode", "plan"]
    args = json.loads(mint[mint.index("--args") + 1])
    assert args["template"] == "hand-land"
    assert args["title"] == SUBJECT
    assert args["vendor"] == "anthropic"
    # The held land is pinned to the pushed commit: the reviewer judges it
    # and the lander takes it (main's pending_land.head contract).
    assert args["head"] == head
    assert f"subject: {SUBJECT}" in args["summary"]
    assert "Body line for the reviewer." in args["summary"]
    assert resume == [
        "tools", "tag", "--kind", "todo", "--id", "100",
        "--add", json.dumps(["STATUS:open"]),
    ]  # fmt: skip
    out = capsys.readouterr().out
    assert "td101" in out and "refs/factory/slice/101" in out
    assert f"'{SUBJECT} (td101)'" in out  # the trailer the release gate links by


def test_a_subject_argument_and_vendor_ride_the_mint(
    mod: ModuleType, world: dict[str, Path]
) -> None:
    assert (
        mod.run_factory_review(
            ["feat(x): other subject", "--vendor", "openai"], cwd=world["clone"]
        )
        == 0
    )
    mint = _calls(world)[0]
    args = json.loads(mint[mint.index("--args") + 1])
    assert args["title"] == "feat(x): other subject"
    assert args["vendor"] == "openai"


def test_an_unknown_vendor_is_refused_before_any_write(
    mod: ModuleType, world: dict[str, Path]
) -> None:
    """A vendor no lane carries would exclude nothing from the reviewer
    pick, so a same-vendor lane could review the diff: refuse it."""
    with pytest.raises(SystemExit) as exc:
        mod.run_factory_review(["--vendor", "claude-code"], cwd=world["clone"])
    assert exc.value.code == 2
    assert _calls(world) == []


def test_a_mint_failure_pushes_nothing(
    mod: ModuleType,
    world: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FAKE_FAIL", "mint")
    assert mod.run_factory_review([], cwd=world["clone"]) == 1
    assert len(_calls(world)) == 1  # the mint only: nothing to retire
    assert _git(world["origin"], "for-each-ref", "refs/factory/") == ""
    assert "the plan mint failed" in capsys.readouterr().err


def test_a_push_failure_retires_the_plan(
    mod: ModuleType, world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _git(
        world["clone"],
        "remote",
        "set-url",
        "--push",
        "origin",
        str(world["origin"]) + "-gone",
    )
    assert mod.run_factory_review([], cwd=world["clone"]) == 1
    mint, retire = _calls(world)
    assert mint[1] == "put"
    assert retire[:6] == ["tools", "delete", "--kind", "todo", "--id", "100"]
    err = capsys.readouterr().err
    assert (
        "push of refs/factory/slice/101 failed" in err and "retired plan td100" in err
    )


def test_a_resume_failure_retires_the_plan_and_drops_the_ref(
    mod: ModuleType,
    world: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FAKE_FAIL", "tag")
    assert mod.run_factory_review([], cwd=world["clone"]) == 1
    verbs = [c[1] for c in _calls(world)]
    assert verbs == ["put", "tag", "delete"]
    assert _git(world["origin"], "for-each-ref", "refs/factory/") == ""
    assert "retired plan td100" in capsys.readouterr().err


def test_a_failed_retire_says_so(
    mod: ModuleType,
    world: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FAKE_FAIL", "delete")
    _git(
        world["clone"],
        "remote",
        "set-url",
        "--push",
        "origin",
        str(world["origin"]) + "-gone",
    )
    assert mod.run_factory_review([], cwd=world["clone"]) == 1
    assert "COULD NOT retire plan td100" in capsys.readouterr().err


def test_a_mint_answer_without_node_ids_fails_closed(
    mod: ModuleType,
    world: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    quiet = tmp_path / "quiet_cli.py"
    quiet.write_text("print('minted plan')\n", encoding="utf-8")
    monkeypatch.setenv("PRECIS_FACTORY_REVIEW_CLI", f"{sys.executable} {quiet}")
    assert mod.run_factory_review([], cwd=world["clone"]) == 1
    assert _git(world["origin"], "for-each-ref", "refs/factory/") == ""


def test_refuses_on_main(mod: ModuleType, world: dict[str, Path]) -> None:
    _git(world["clone"], "checkout", "-q", "main")
    assert mod.run_factory_review([], cwd=world["clone"]) == 1
    assert _calls(world) == []


def test_refuses_uncommitted_files(mod: ModuleType, world: dict[str, Path]) -> None:
    (world["clone"] / "c.txt").write_text("c", encoding="utf-8")
    assert mod.run_factory_review([], cwd=world["clone"]) == 1
    assert _calls(world) == []


def test_ignores_uncommitted_claude_bookkeeping(
    mod: ModuleType, world: dict[str, Path]
) -> None:
    (world["clone"] / ".claude").mkdir()
    (world["clone"] / ".claude" / "note.md").write_text("n", encoding="utf-8")
    assert mod.run_factory_review([], cwd=world["clone"]) == 0


def test_refuses_a_branch_with_nothing_ahead(
    mod: ModuleType, world: dict[str, Path]
) -> None:
    _git(world["clone"], "checkout", "-q", "-b", "empty", "origin/main")
    assert mod.run_factory_review([], cwd=world["clone"]) == 1
    assert _calls(world) == []


def test_refuses_a_non_conventional_subject(
    mod: ModuleType, world: dict[str, Path]
) -> None:
    assert mod.run_factory_review(["tidy up"], cwd=world["clone"]) == 1
    assert _calls(world) == []


def test_refuses_without_a_prod_dsn(
    mod: ModuleType,
    world: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("PRECIS_FACTORY_REVIEW_CLI")
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    assert mod.run_factory_review([], cwd=world["clone"]) == 1
    assert _git(world["origin"], "for-each-ref", "refs/factory/") == ""


def test_dry_run_writes_nothing(
    mod: ModuleType, world: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    assert mod.run_factory_review(["--dry-run"], cwd=world["clone"]) == 0
    assert _calls(world) == []
    assert _git(world["origin"], "for-each-ref", "refs/factory/") == ""
    assert "would mint" in capsys.readouterr().out


def test_ship_routes_the_verb_without_running_a_ship() -> None:
    """``scripts/ship --factory-review`` hands over to the helper before any
    ship machinery (state record, lock, gate) starts."""
    proc = subprocess.run(
        [str(REPO / "scripts" / "ship"), "--factory-review", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        env={**os.environ, "PRECIS_SHIP_STATE_FILE": "/nonexistent/state"},
    )
    assert proc.returncode == 0, proc.stderr
    assert "scripts/ship --factory-review" in proc.stdout
    assert "SHIP_STATUS" not in proc.stdout + proc.stderr
