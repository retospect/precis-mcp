"""Tests for the pure and command-running checks of flow step commits."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from precis.flow import tree
from precis.flow.checks import (
    Commands,
    PytestRun,
    acceptance_points,
    collect_ids,
    green,
    is_test,
    judge_code,
    judge_tests,
    parse_pytest,
    plan_problem,
    red,
    run_pytest,
    scope,
    unnamed,
)
from precis.flow.host import LocalHost
from precis.flow.tree import Change

TODO_TEXT = """problem: something.

acceptance:
1. first point.
2. second point.
3. third point.

out of scope: other things.
"""

TEST_FILE = "tests/test_calc.py"
EXTRA_TEST_FILE = "tests/test_extra.py"
TEST_FILES = [TEST_FILE, EXTRA_TEST_FILE]


def valid_plan() -> dict[str, Any]:
    return {
        "files": ["pkg/calc.py"],
        "test_paths": [TEST_FILE],
        "approach": "Fix subtraction and run the focused tests.",
        "tests": [
            {"acceptance": [1, 2], "test": f"{TEST_FILE}::test_add"},
            {"acceptance": 3, "test": f"{TEST_FILE}::test_subtract"},
        ],
        "left_out": [],
    }


def test_is_test() -> None:
    assert is_test("tests/test_calc.py")
    assert not is_test("pkg/calc.py")
    assert not is_test("tests")


def test_acceptance_points_reads_the_numbered_block() -> None:
    assert acceptance_points(TODO_TEXT) == [1, 2, 3]


def test_acceptance_points_accepts_parentheses_and_uppercase() -> None:
    text = "ACCEPTANCE\n2) second.\n10) tenth.\n\ntrailer\n"
    assert acceptance_points(text) == [2, 10]


def test_acceptance_points_without_block() -> None:
    assert acceptance_points("problem: something.\n\n1. not in the block.\n") == []


def test_plan_problem_accepts_a_sound_plan_with_a_list_of_ints() -> None:
    assert plan_problem(TODO_TEXT, valid_plan()) is None


def test_plan_problem_misses_point_3() -> None:
    plan = valid_plan()
    plan["tests"] = [{"acceptance": [1, 2], "test": f"{TEST_FILE}::test_add"}]
    problem = plan_problem(TODO_TEXT, plan)
    assert problem is not None
    assert "3" in problem


def test_plan_problem_rejects_a_test_path_outside_tests() -> None:
    plan = valid_plan()
    plan["test_paths"] = ["pkg/test_calc.py"]
    assert plan_problem(TODO_TEXT, plan) is not None


def test_plan_problem_rejects_a_path_that_leaves_the_repository() -> None:
    for key, path in (("files", "../outside.py"), ("test_paths", "tests/../../x.py")):
        plan = valid_plan()
        plan[key] = [path]
        assert plan_problem(TODO_TEXT, plan) == (
            "The plan's paths must be relative and stay inside the repository."
        )


def test_plan_problem_rejects_a_todo_without_acceptance_points() -> None:
    assert plan_problem("problem: something.\n", valid_plan()) is not None


@pytest.mark.parametrize(
    "plan",
    [
        None,
        {**valid_plan(), "files": []},
        {**valid_plan(), "files": ["tests/test_calc.py"]},
        {**valid_plan(), "approach": ""},
        {**valid_plan(), "tests": [{"acceptance": 1, "test": ""}]},
        {**valid_plan(), "left_out": [{"what": "x", "why": ""}]},
    ],
    ids=[
        "not a dict",
        "empty files",
        "implementation file under tests",
        "empty approach",
        "empty test name",
        "empty left-out reason",
    ],
)
def test_plan_problem_rejects_bad_shapes(plan: object) -> None:
    assert plan_problem(TODO_TEXT, plan) is not None


@pytest.mark.parametrize(
    ("kind", "changes", "plan_files", "ok", "breach"),
    [
        ("code", [Change(TEST_FILE, "M")], {"pkg/calc.py"}, False, False),
        ("fix", [Change(TEST_FILE, "M")], {"pkg/calc.py"}, True, False),
        ("code", [Change("pkg/other.py", "M")], {"pkg/calc.py"}, False, True),
        ("tests", [Change("pkg/calc.py", "M")], {"pkg/calc.py"}, False, True),
        ("code", [], {"pkg/calc.py"}, False, False),
        ("code", [Change("pkg/calc.py", "M")], {"pkg/calc.py"}, True, False),
        ("tests", [Change(TEST_FILE, "A")], set(), True, False),
    ],
    ids=[
        "tests-only change at the code step",
        "the same change at the fix step",
        "file outside the plan",
        "non-test file at the test step",
        "no change",
        "planned file at the code step",
        "test file at the test step",
    ],
)
def test_scope_rows(
    kind: str,
    changes: list[Change],
    plan_files: set[str],
    ok: bool,
    breach: bool,
) -> None:
    verdict = scope(kind, changes, plan_files)
    assert verdict.ok is ok
    assert verdict.scope_breach is breach
    if not ok:
        assert verdict.report


def test_scope_unknown_kind() -> None:
    with pytest.raises(ValueError):
        scope("review", [], set())


def pytest_run(
    rc: int | None = 1,
    failed: tuple[str, ...] = (),
    errors: tuple[str, ...] = (),
) -> PytestRun:
    return PytestRun(rc, failed, errors, "1 failed in 0.01s", "TAIL")


@pytest.mark.parametrize(
    ("run", "old_ids", "changed", "fragment"),
    [
        (
            pytest_run(failed=(f"{TEST_FILE}::test_add",)),
            {f"{TEST_FILE}::test_add"},
            {TEST_FILE},
            "not new",
        ),
        (
            pytest_run(failed=(f"{TEST_FILE}::test_add",)),
            set(),
            set(),
            "not new",
        ),
        (
            pytest_run(errors=(f"{TEST_FILE}::test_add",)),
            set(),
            {TEST_FILE},
            "errors",
        ),
        (pytest_run(rc=0), set(), {TEST_FILE}, "not 1"),
    ],
    ids=[
        "false red",
        "broken old test",
        "error instead of failure",
        "all green at the test step",
    ],
)
def test_red_failure_rows(
    run: PytestRun, old_ids: set[str], changed: set[str], fragment: str
) -> None:
    verdict = red(run, old_ids, changed)
    assert not verdict.ok
    assert fragment in verdict.report
    assert verdict.report.endswith(run.tail)


def test_red_accepts_only_new_failures() -> None:
    run = pytest_run(failed=(f"{TEST_FILE}::test_subtract",))
    assert red(run, {f"{TEST_FILE}::test_add"}, {TEST_FILE}).ok


def test_green_accepts_exit_zero() -> None:
    assert green(pytest_run(rc=0)).ok


def test_green_failure_reports_exit_ids_and_tail() -> None:
    failed = tuple(f"tests/test_calc.py::test_{number}" for number in range(9))
    run = pytest_run(rc=1, failed=failed)
    verdict = green(run)
    assert not verdict.ok
    assert "exit 1" in verdict.report
    assert "test_7" in verdict.report
    assert "test_8" not in verdict.report
    assert verdict.report.endswith(run.tail)


@pytest.mark.parametrize(
    ("changed", "named", "ok"),
    [
        ({TEST_FILE}, {}, False),
        ({TEST_FILE}, {TEST_FILE: "The behavior was narrowed."}, True),
    ],
    ids=["emptied tests, not named", "emptied tests, named"],
)
def test_unnamed_rows(changed: set[str], named: dict[str, str], ok: bool) -> None:
    verdict = unnamed(changed, named)
    assert verdict.ok is ok
    if not ok:
        assert TEST_FILE in verdict.report
        assert "names the file and the reason" in verdict.report


FAILED_OUTPUT = """============================= test session starts ==============================
collected 2 items

tests/test_calc.py F.E                                                        [100%]

=================================== ERRORS ====================================
______________ ERROR at tests/test_calc.py::test_error ______________
ValueError: broken
================================== FAILURES ===================================
______________________________ test_add ______________________________________
assert 1 == 2
=========================== short test summary info ============================
FAILED tests/test_calc.py::test_add - assert 1 == 2
ERROR tests/test_calc.py::test_error - ValueError: broken
========================= 1 failed, 1 error in 0.03s =========================
"""


def test_parse_pytest_failures_and_errors() -> None:
    run = parse_pytest(1, FAILED_OUTPUT)
    assert run.failed == (f"{TEST_FILE}::test_add",)
    assert run.errors == (f"{TEST_FILE}::test_error",)
    assert run.summary == "1 failed, 1 error in 0.03s"
    assert run.tail == FAILED_OUTPUT[-1400:]


def test_parse_pytest_all_passed() -> None:
    text = "..\n============================== 2 passed in 0.01s ==============================\n"
    run = parse_pytest(0, text)
    assert run.failed == ()
    assert run.errors == ()
    assert run.summary == "2 passed in 0.01s"


def test_parse_pytest_no_tests_ran() -> None:
    text = "collected 0 items\n========================= no tests ran in 0.01s =========================\n"
    run = parse_pytest(5, text)
    assert run.rc == 5
    assert run.summary == "no tests ran in 0.01s"


@dataclass(frozen=True, slots=True)
class ChainRepo:
    root: Path
    work: Path
    host: LocalHost
    base: str
    tests_sha: str
    green_sha: str
    deleted_sha: str
    emptied_sha: str
    test_changes: tuple[Change, ...]
    code_changes: tuple[Change, ...]


def run_git(cwd: Path, *args: str) -> str:
    """Run a fixture-setup git command inside a temporary repository."""
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=flow@precis.invalid",
            *args,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def write(root: Path, path: str, text: str) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


BASE_CALC = '''"""Small arithmetic package."""


def add(left: int, right: int) -> int:
    return left + right


def subtract(left: int, right: int) -> int:
    return left + right
'''

FIXED_CALC = '''"""Small arithmetic package."""


def add(left: int, right: int) -> int:
    return left + right


def subtract(left: int, right: int) -> int:
    return left - right
'''

BASE_TEST = """from pkg.calc import add


def test_add() -> None:
    assert add(1, 2) == 3
"""

STEP_TEST = """from pkg.calc import add, subtract


def test_add() -> None:
    assert add(1, 2) == 3


def test_subtract() -> None:
    assert subtract(5, 2) == 3
"""

EXTRA_TEST = """from pkg.calc import add


def test_add_zero() -> None:
    assert add(2, 0) == 2
"""


@pytest.fixture(scope="module")
def cmds() -> Commands:
    return Commands(
        pytest=(sys.executable, "-m", "pytest"),
        ruff=(sys.executable, "-m", "ruff"),
        timeout_s=20.0,
    )


@pytest.fixture(scope="module")
def chain(tmp_path_factory: pytest.TempPathFactory) -> ChainRepo:
    root = tmp_path_factory.mktemp("checks-repo")
    origin = root / "origin"
    origin.mkdir()
    host = LocalHost(root=root)
    run_git(origin, "init", "--quiet")
    write(origin, "pkg/calc.py", BASE_CALC)
    write(origin, TEST_FILE, BASE_TEST)
    write(origin, ".gitignore", "ignored/\n*.log\n")
    run_git(origin, "add", "-A")
    run_git(origin, "commit", "--quiet", "-m", "base")
    base = run_git(origin, "rev-parse", "HEAD")

    work = tree.clone(host, origin.as_uri(), base, "chain-build")
    write(work, TEST_FILE, STEP_TEST)
    write(work, EXTRA_TEST_FILE, EXTRA_TEST)
    test_changes = tuple(tree.stage(host, work, base))
    tests_sha = tree.commit(host, work, "red tests")

    write(work, "pkg/calc.py", FIXED_CALC)
    code_changes = tuple(tree.stage(host, work, tests_sha))
    green_sha = tree.commit(host, work, "fix subtraction")

    (work / TEST_FILE).unlink()
    tree.stage(host, work, green_sha)
    deleted_sha = tree.commit(host, work, "delete a test")

    tree.restore(host, work, green_sha, [TEST_FILE])
    write(work, TEST_FILE, "")
    tree.stage(host, work, deleted_sha)
    emptied_sha = tree.commit(host, work, "empty a test")
    return ChainRepo(
        root=root,
        work=work,
        host=host,
        base=base,
        tests_sha=tests_sha,
        green_sha=green_sha,
        deleted_sha=deleted_sha,
        emptied_sha=emptied_sha,
        test_changes=test_changes,
        code_changes=code_changes,
    )


def checkout(chain: ChainRepo, commit: str, name: str) -> Path:
    return tree.clone(chain.host, str(chain.work), commit, name)


@pytest.fixture(scope="module")
def old_ids(chain: ChainRepo, cmds: Commands) -> frozenset[str]:
    base_checkout = checkout(chain, chain.base, "base-ids")
    return collect_ids(chain.host, base_checkout, cmds, ["tests"])


def test_collect_ids_collects_node_ids(old_ids: frozenset[str]) -> None:
    assert f"{TEST_FILE}::test_add" in old_ids


def test_run_pytest_without_an_existing_path(chain: ChainRepo, cmds: Commands) -> None:
    run = run_pytest(chain.host, chain.work, cmds, ["tests/missing.py"])
    assert run.rc == 5
    assert run.summary == "no test path exists"


def test_judge_tests_accepts_a_new_failing_test(
    chain: ChainRepo, cmds: Commands, old_ids: frozenset[str]
) -> None:
    clean = checkout(chain, chain.tests_sha, "judge-tests-ok")
    checked = judge_tests(
        chain.host,
        clean,
        cmds,
        paths=TEST_FILES,
        old_ids=old_ids,
        changes=chain.test_changes,
    )
    assert checked.verdict.ok, checked.verdict.report
    assert checked.facts["pytest_exit"] == 1
    assert "1 failed" in str(checked.facts["pytest"])
    assert checked.facts["ruff"] == "clean"
    assert checked.facts["paths"] == TEST_FILES
    assert checked.facts["failing_tests"] == [f"{TEST_FILE}::test_subtract"]


def test_judge_tests_rejects_a_test_step_that_breaks_an_old_test(
    chain: ChainRepo, cmds: Commands, old_ids: frozenset[str]
) -> None:
    clean = checkout(chain, chain.base, "judge-tests-broken")
    write(clean, TEST_FILE, BASE_TEST.replace("== 3", "== 4"))
    changes = tree.stage(chain.host, clean, chain.base)
    tree.commit(chain.host, clean, "break an old test")
    checked = judge_tests(
        chain.host,
        clean,
        cmds,
        paths=[TEST_FILE],
        old_ids=old_ids,
        changes=changes,
    )
    assert not checked.verdict.ok
    assert f"{TEST_FILE}::test_add" in checked.verdict.report


def test_judge_code_accepts_a_green_change_with_matching_tests(
    chain: ChainRepo, cmds: Commands
) -> None:
    clean = checkout(chain, chain.green_sha, "judge-code-green")
    checked = judge_code(
        chain.host,
        clean,
        cmds,
        paths=TEST_FILES,
        changes=chain.code_changes,
        tests_commit=chain.tests_sha,
        tests_files=TEST_FILES,
        named={},
    )
    assert checked.verdict.ok, checked.verdict.report
    assert checked.facts["pytest_exit"] == 0
    assert checked.facts["tests_of_step_200"] == {"match": True, "files": TEST_FILES}


def test_judge_code_rejects_a_deleted_test_file(
    chain: ChainRepo, cmds: Commands
) -> None:
    clean = checkout(chain, chain.deleted_sha, "judge-code-deleted")
    changes = [*chain.code_changes, Change(TEST_FILE, "D")]
    checked = judge_code(
        chain.host,
        clean,
        cmds,
        paths=TEST_FILES,
        changes=changes,
        tests_commit=chain.tests_sha,
        tests_files=TEST_FILES,
        named={},
    )
    assert not checked.verdict.ok
    assert TEST_FILE in checked.verdict.report


def test_judge_code_rejects_an_emptied_test_file_not_named(
    chain: ChainRepo, cmds: Commands
) -> None:
    clean = checkout(chain, chain.emptied_sha, "judge-code-unnamed")
    changes = [*chain.code_changes, Change(TEST_FILE, "M")]
    checked = judge_code(
        chain.host,
        clean,
        cmds,
        paths=TEST_FILES,
        changes=changes,
        tests_commit=chain.tests_sha,
        tests_files=TEST_FILES,
        named={},
    )
    assert not checked.verdict.ok
    assert TEST_FILE in checked.verdict.report


def test_judge_code_named_emptied_test_replays_the_original(
    chain: ChainRepo, cmds: Commands
) -> None:
    clean = checkout(chain, chain.emptied_sha, "judge-code-named")
    changes = [*chain.code_changes, Change(TEST_FILE, "M")]
    named = {TEST_FILE: "The answer names this simplification."}
    checked = judge_code(
        chain.host,
        clean,
        cmds,
        paths=TEST_FILES,
        changes=changes,
        tests_commit=chain.tests_sha,
        tests_files=TEST_FILES,
        named=named,
    )
    assert checked.verdict.ok, checked.verdict.report
    facts = checked.facts["tests_of_step_200"]
    assert isinstance(facts, dict)
    assert facts["match"] is False
    assert facts["changed"] == [{"file": TEST_FILE, "why": named[TEST_FILE]}]
    assert facts["original_on_candidate"]["exit"] == 0
    assert facts["original_on_candidate"]["failed"] == []
    assert (clean / TEST_FILE).read_text(encoding="utf-8") == ""


def test_the_checks_ask_the_host_whether_a_file_exists(
    chain: ChainRepo, cmds: Commands, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker's account cannot look into the sessions' account's home."""
    clean = checkout(chain, chain.green_sha, "judge-code-host-asked")

    def refuse(self: Path, **_: object) -> bool:
        raise PermissionError(str(self))

    monkeypatch.setattr(Path, "exists", refuse)
    checked = judge_code(
        chain.host,
        clean,
        cmds,
        paths=TEST_FILES,
        changes=chain.code_changes,
        tests_commit=chain.tests_sha,
        tests_files=TEST_FILES,
        named={},
    )
    assert checked.verdict.ok, checked.verdict.report
