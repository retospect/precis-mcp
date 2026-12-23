"""A whole chain on a throwaway repository, with a scripted vendor program.

The queue is left out: the loop below does what a worker does between two
rows. Git, pytest, ruff and the runner's checks are real.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from precis.flow import checks, rules, steps, vendors
from precis.flow.brief import Todo
from precis.flow.coding import CODING
from precis.flow.host import LocalHost
from precis.load.pick import Pick

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
TODO = (
    "Add calc.double.\n\nacceptance:\n"
    "1. calc.double(n) returns n times two.\n"
    "2. calc.add keeps working.\n"
)
PLAN = {
    "files": ["pkg/calc.py"],
    "test_paths": ["tests/test_calc.py"],
    "approach": "One new function beside add.",
    "tests": [
        {"acceptance": 1, "test": "double(4) is 8"},
        {"acceptance": 2, "test": "the existing test of add"},
    ],
    "left_out": [{"what": "a CLI", "why": "no acceptance point asks for one"}],
}
CALC = "def add(a, b):\n    return a + b\n"
DOUBLE = CALC + "\n\ndef double(n):\n    return n * 2\n"
TEST = "from pkg import calc\n\n\ndef test_add():\n    assert calc.add(1, 2) == 3\n"
TEST_DOUBLE = TEST + "\n\ndef test_double():\n    assert calc.double(4) == 8\n"
VENDOR = """
import json, re, sys
from pathlib import Path

book = Path(sys.argv[1])
brief = sys.stdin.read()
label = re.search(r"^Step (\\d+), model class", brief, re.M).group(1)
turns = json.loads(book.read_text(encoding="utf-8"))
turn = turns[label].pop(0)
book.write_text(json.dumps(turns), encoding="utf-8")
seen = len(list(book.parent.glob("brief-*.txt")))
(book.parent / f"brief-{seen:02d}-{label}.txt").write_text(brief, encoding="utf-8")
for path, text in (turn.get("write") or {}).items():
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding="utf-8")
answer = json.dumps(turn["answer"])
print(json.dumps({"is_error": False, "result": "My answer follows. " + answer}))
"""


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return done.stdout.strip()


@pytest.fixture
def remote(tmp_path: Path) -> tuple[Path, str]:
    """A bare repository with one commit on main."""
    seed = tmp_path / "seed"
    (seed / "pkg").mkdir(parents=True)
    (seed / "tests").mkdir()
    (seed / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (seed / "pkg" / "calc.py").write_text(CALC, encoding="utf-8")
    (seed / "tests" / "test_calc.py").write_text(TEST, encoding="utf-8")
    (seed / ".gitignore").write_text(
        "__pycache__/\n.pytest_cache/\n.ruff_cache/\n", encoding="utf-8"
    )
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "base")
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    return bare, _git(seed, "rev-parse", "HEAD")


def _ok(summary: str, **more: object) -> dict[str, object]:
    return {"answer": {"outcome": "OK", "summary": summary, **more}}


def _chain(tmp_path, monkeypatch, remote, turns):
    """Run steps until the chain ends; returns every move and the briefs."""
    bare, base = remote
    book = tmp_path / "book" / "turns.json"
    book.parent.mkdir()
    book.write_text(json.dumps(turns), encoding="utf-8")
    program = tmp_path / "vendor.py"
    program.write_text(VENDOR, encoding="utf-8")
    monkeypatch.setattr(
        vendors,
        "session_argv",
        lambda *a, **k: [sys.executable, str(program), str(book)],
    )
    work_root = tmp_path / "work"
    work_root.mkdir()
    host = LocalHost(root=work_root)
    cmds = checks.Commands(
        pytest=(sys.executable, "-m", "pytest"), ruff=(sys.executable, "-m", "ruff")
    )
    label, chain = "100", rules.start(1, "coding", base, NOW.isoformat())
    moves: list[rules.Move] = []
    for n in range(20):
        step = CODING[label]
        exclude, only = step.runner.vendors(chain)
        vendor = only or next(v for v in ("claude", "openai") if v not in exclude)
        group = step.classes[chain.floor]
        pick = Pick(f"{vendor}-{group}", "claude", "m", None, vendor, group)
        work = steps.Work(
            host=host,
            cmds=cmds,
            remote=str(bare),
            step=step,
            chain=chain,
            todo=Todo(1, TODO),
            pick=pick,
            run=100 + n,
            reclaims=0,
            now=NOW,
            tick=lambda: True,
        )
        result = step.runner.attempt(work)
        attempt = rules.Attempt(group, pick.key, vendor, "m")
        moves.append(rules.decide(CODING, label, chain, attempt, result))
        if moves[-1].kind in ("done", "blocked"):
            briefs = sorted(book.parent.glob("brief-*.txt"))
            assert list(work_root.iterdir()) == [], "every clone is removed"
            return moves, [b.read_text(encoding="utf-8") for b in briefs]
        assert moves[-1].label is not None
        label, chain = moves[-1].label, moves[-1].chain
    raise AssertionError("the chain did not end")


def _refs(bare: Path) -> dict[str, str]:
    out = _git(bare, "for-each-ref", "--format=%(refname) %(objectname)")
    pairs = (line.split() for line in out.splitlines())
    return {ref: sha for ref, sha in pairs if ref.startswith("refs/cand/")}


def test_plan_tests_code_review_lands(tmp_path, monkeypatch, remote):
    turns = {
        "100": [_ok("plan", plan=PLAN)],
        "200": [{**_ok("tests"), "write": {"tests/test_calc.py": TEST_DOUBLE}}],
        "300": [{**_ok("code"), "write": {"pkg/calc.py": DOUBLE}}],
        "500": [{"answer": {"outcome": "LAND", "summary": "does what is asked"}}],
    }
    moves, briefs = _chain(tmp_path, monkeypatch, remote, turns)
    assert [m.kind for m in moves] == ["next", "next", "next", "done"]
    last = moves[-1]
    assert last.chain.plan == PLAN and last.chain.writer_vendor == "claude"
    assert last.event["vendor"] == "openai", "another vendor reviews"
    bare, base = remote
    refs = _refs(bare)
    assert sorted(refs) == ["refs/cand/101/0", "refs/cand/102/0"]
    assert refs["refs/cand/101/0"] == last.chain.tests_commit
    assert refs["refs/cand/102/0"] == last.chain.head
    assert _git(bare, "show", f"{last.chain.head}:pkg/calc.py") == DOUBLE.strip()
    assert _git(bare, "rev-parse", "main") == base, "main is untouched"
    assert "refs/cand/102/0" in rules.done_comment(last)
    plan_brief, tests_brief, code_brief, review_brief = briefs
    assert "== Plan of the plan step" not in plan_brief
    assert "a CLI" in tests_brief and "Do not commit" in code_brief
    assert "Diff since the chain's base" in review_brief
    assert '"match": true' in review_brief and "1 failed" in code_brief


def test_failed_attempts_repeat_and_a_fix_goes_back_to_review(
    tmp_path, monkeypatch, remote
):
    thin = {**PLAN, "tests": PLAN["tests"][:1]}
    emptied = "def test_nothing():\n    assert True\n"
    named = [{"file": "tests/test_calc.py", "why": "the tests were too strict"}]
    turns = {
        "100": [_ok("thin plan", plan=thin), _ok("plan", plan=PLAN)],
        "200": [{**_ok("tests"), "write": {"tests/test_calc.py": TEST_DOUBLE}}],
        "300": [
            {**_ok("outside"), "write": {"pkg/calc.py": DOUBLE, "README.md": "x\n"}},
            {
                **_ok("emptied"),
                "write": {"pkg/calc.py": DOUBLE, "tests/test_calc.py": emptied},
            },
            {
                **_ok("emptied and named", test_changes=named),
                "write": {"pkg/calc.py": DOUBLE, "tests/test_calc.py": emptied},
            },
        ],
        "500": [
            {
                "answer": {
                    "outcome": "FIX",
                    "summary": "tests emptied",
                    "findings": ["tests/test_calc.py:1: the tests prove nothing"],
                }
            },
            {"answer": {"outcome": "LAND", "summary": "restored"}},
        ],
        "310": [{**_ok("restored"), "write": {"tests/test_calc.py": TEST_DOUBLE}}],
    }
    moves, briefs = _chain(tmp_path, monkeypatch, remote, turns)
    kinds = [(m.kind, m.label) for m in moves]
    assert kinds == [
        ("again", "100"),
        ("next", "200"),
        ("next", "300"),
        ("again", "300"),
        ("again", "300"),
        ("next", "500"),
        ("next", "310"),
        ("next", "500"),
        ("done", None),
    ]
    refused, breach, unnamed = moves[0], moves[3], moves[4]
    assert "2" in (refused.chain.report or "")
    assert breach.event["failure"] == "scope breach" and breach.chain.floor == 2
    assert "README.md" in (breach.chain.report or "")
    assert "tests/test_calc.py" in (unnamed.chain.report or "")
    reviewed = moves[5].chain
    assert reviewed.named == {"tests/test_calc.py": "the tests were too strict"}
    kept = (reviewed.receipt or {})["tests_of_step_200"]
    assert kept["match"] is False and kept["original_on_candidate"]["exit"] == 0
    assert moves[6].chain.findings == ("tests/test_calc.py:1: the tests prove nothing",)
    assert moves[7].event["vendor"] == reviewed.writer_vendor, "the writer fixes"
    assert moves[7].chain.named == {}, "the test file is as the test step wrote it"
    fix_brief = briefs[7]
    assert "the tests prove nothing" in fix_brief
    assert len(_refs(remote[0])) == 3, "a failed attempt pushes nothing"


def test_a_block_ends_the_chain_with_the_models_question(tmp_path, monkeypatch, remote):
    ask = {"outcome": "BLOCK", "summary": "unclear", "question": "Which n?"}
    moves, _ = _chain(tmp_path, monkeypatch, remote, {"100": [{"answer": ask}]})
    [move] = moves
    assert (move.kind, move.label, move.question) == ("blocked", "100", "Which n?")
    assert rules.read_state(rules.blocked_comment(move))["step"] == "100"
