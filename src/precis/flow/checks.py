"""Checks of a step's commit: scope, red and green pytest, lint and test integrity."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, TypeGuard

from precis.flow.host import Host, Ran
from precis.flow.tree import Change, GitError, changed_since, restore


@dataclass(frozen=True, slots=True)
class Commands:
    """The repository's fixed check commands, the same on every host."""

    pytest: tuple[str, ...] = ("uv", "run", "--frozen", "--quiet", "pytest")
    ruff: tuple[str, ...] = ("uv", "run", "--frozen", "--quiet", "ruff")
    timeout_s: float = 900.0


@dataclass(frozen=True, slots=True)
class PytestRun:
    rc: int | None  # None when stopped at the timeout
    failed: tuple[str, ...]  # node ids on "FAILED <id>" lines of the -rfE summary
    errors: tuple[str, ...]  # ids on "ERROR <id>" lines
    summary: str  # pytest's last summary line, at most 200 characters
    tail: str  # the last 1,400 characters of the output


@dataclass(frozen=True, slots=True)
class Verdict:
    ok: bool
    report: str = ""  # on failure: the text the next attempt reads
    scope_breach: bool = False  # a change outside the allowed files


@dataclass(frozen=True, slots=True)
class Checked:
    verdict: Verdict
    facts: Mapping[str, Any]  # JSON-able facts for the receipt and the review


def is_test(path: str) -> bool:
    """True for a path below the repository's test tree."""
    return path.startswith("tests/")


def acceptance_points(todo_text: str) -> list[int]:
    """The numbers in the todo's acceptance block."""
    points: list[int] = []
    in_block = False
    for line in todo_text.splitlines():
        if not in_block:
            if re.match(r"acceptance\b:?", line, re.IGNORECASE):
                in_block = True
            continue
        if not line.strip():
            break
        match = re.match(r"\s*(\d+)[.)]\s+", line)
        if match:
            points.append(int(match.group(1)))
    return points


def _escapes(path: str) -> bool:
    pure = PurePosixPath(path)
    return pure.is_absolute() or ".." in pure.parts


def _plain_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def plan_problem(todo_text: str, plan: object) -> str | None:
    """The first problem of a step plan, or ``None`` when it is sound."""
    if not isinstance(plan, dict):
        return "The plan must be a dict."
    files = plan.get("files")
    if (
        not isinstance(files, list)
        or not files
        or any(not isinstance(path, str) for path in files)
    ):
        return "The plan needs a non-empty files list of strings."
    if any(is_test(path) for path in files):
        return "The plan files may not be under tests/."
    test_paths = plan.get("test_paths")
    if (
        not isinstance(test_paths, list)
        or not test_paths
        or any(not isinstance(path, str) or not is_test(path) for path in test_paths)
    ):
        return "The plan needs a non-empty test_paths list of strings under tests/."
    if any(_escapes(path) for path in (*files, *test_paths)):
        return "The plan's paths must be relative and stay inside the repository."
    approach = plan.get("approach")
    if not isinstance(approach, str) or not approach:
        return "The plan needs a non-empty approach string."
    tests = plan.get("tests")
    if not isinstance(tests, list):
        return "The plan needs a tests list."
    covered: set[int] = set()
    for entry in tests:
        if not isinstance(entry, dict):
            return "The plan tests entries must be dicts."
        acceptance = entry.get("acceptance")
        if _plain_int(acceptance):
            covered.add(acceptance)
        elif isinstance(acceptance, list) and all(_plain_int(x) for x in acceptance):
            covered.update(acceptance)
        else:
            return "Every tests entry needs acceptance as an int or a list of ints."
        test = entry.get("test")
        if not isinstance(test, str) or not test:
            return "Every tests entry needs a non-empty test string."
    left_out = plan.get("left_out")
    if not isinstance(left_out, list):
        return "The plan needs a left_out list."
    for entry in left_out:
        if not isinstance(entry, dict):
            return "The plan left_out entries must be dicts."
        what = entry.get("what")
        why = entry.get("why")
        if not isinstance(what, str) or not what or not isinstance(why, str) or not why:
            return "The plan left_out entries need non-empty what and why strings."
    points = acceptance_points(todo_text)
    if not points:
        return "The todo has no acceptance points."
    missing = [point for point in points if point not in covered]
    if missing:
        return f"The plan misses acceptance point(s) {', '.join(map(str, missing))}."
    return None


def scope(kind: str, changes: Sequence[Change], plan_files: Collection[str]) -> Verdict:
    """Whether the changed files stay inside what this step kind may touch."""
    if kind not in {"tests", "code", "fix"}:
        raise ValueError(f"unknown step kind {kind!r}")
    if not changes:
        return Verdict(False, "No file changed; this step must change files.")
    if kind == "tests":
        outside = sorted(
            {change.path for change in changes if not is_test(change.path)}
        )
        why = "the tests step may change files under tests/ only"
    else:
        outside = sorted(
            {
                change.path
                for change in changes
                if change.path not in plan_files and not is_test(change.path)
            }
        )
        why = "files must be in the plan or under tests/"
    if outside:
        return Verdict(
            False,
            f"Scope breach: {', '.join(outside)} changed; {why}.",
            scope_breach=True,
        )
    if kind == "code" and all(is_test(change.path) for change in changes):
        return Verdict(False, "The code step must change at least one non-test file.")
    return Verdict(True)


def _summary_line(text: str) -> str:
    lines = []
    for raw in text.splitlines():
        line = raw.strip().strip("= ").strip()
        if line:
            lines.append(line)
    for line in reversed(lines):
        if re.search(r"\b(?:passed|failed|errors?|no tests ran)\b", line):
            return line[:200]
    return (lines[-1] if lines else "")[:200]


def _result_ids(text: str, label: str) -> tuple[str, ...]:
    ids = set()
    prefix = label + " "
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.startswith(prefix):
            continue
        rest = line[len(prefix) :].strip()
        node_id = rest.split(" - ", 1)[0].strip()
        if node_id:
            ids.add(node_id)
    return tuple(sorted(ids))


def parse_pytest(rc: int | None, text: str) -> PytestRun:
    """Parse the output of a quiet pytest run with the short failure summary."""
    return PytestRun(
        rc=rc,
        failed=_result_ids(text, "FAILED"),
        errors=_result_ids(text, "ERROR"),
        summary=_summary_line(text),
        tail=text[-1400:],
    )


def red(run: PytestRun, old_ids: Collection[str], changed: Collection[str]) -> Verdict:
    """The test step's rule: pytest is red only on tests this step added."""
    problems = []
    if run.rc != 1:
        problems.append(f"pytest exit was {run.rc}, not 1")
    if run.errors:
        problems.append("pytest reported errors: " + ", ".join(run.errors))
    stray = sorted(
        node_id
        for node_id in run.failed
        if node_id in old_ids or node_id.split("::", 1)[0] not in changed
    )
    if stray:
        problems.append("failing tests are not new: " + ", ".join(stray))
    if not problems:
        return Verdict(True)
    return Verdict(False, "; ".join(problems) + ".\n" + run.tail)


def green(run: PytestRun) -> Verdict:
    """The code step's rule: pytest exits green."""
    if run.rc == 0:
        return Verdict(True)
    ids = [*(run.failed), *(run.errors)][:8]
    listed = ", ".join(ids) if ids else "no failed or error id parsed"
    return Verdict(False, f"pytest exit {run.rc}: {listed}.\n{run.tail}")


def unnamed(changed: Collection[str], named: Mapping[str, str]) -> Verdict:
    """Whether every changed test-step file carries the answer's named reason."""
    missing = sorted(path for path in changed if path not in named)
    if not missing:
        return Verdict(True)
    return Verdict(
        False,
        "Test files changed without a named reason: "
        + ", ".join(missing)
        + ". A test file of the test step may only change when the answer names "
        "the file and the reason.",
    )


def _exists(host: Host, tree: Path, path: str) -> bool:
    """Whether ``path`` exists in the tree, asked as the tree's owner: the
    worker's own account cannot look into the sessions' account's home."""
    ran = host.run(["test", "-e", str(tree / path)], cwd=tree, timeout_s=30)
    return ran.rc == 0


def _existing(host: Host, tree: Path, paths: Sequence[str]) -> list[str]:
    return [path for path in paths if _exists(host, tree, path)]


def _confined(host: Host, tree: Path, cmds: Commands, argv: Sequence[str]) -> Ran:
    return host.confined(argv, cwd=tree, writable=True, timeout_s=cmds.timeout_s)


def collect_ids(
    host: Host, tree: Path, cmds: Commands, paths: Sequence[str]
) -> frozenset[str]:
    """The test node ids pytest collects below the existing paths."""
    existing = _existing(host, tree, paths)
    if not existing:
        return frozenset()
    argv = [*cmds.pytest, "--collect-only", "-q", "-p", "no:cacheprovider", *existing]
    ran = _confined(host, tree, cmds, argv)
    return frozenset(
        line for line in ran.text.splitlines() if re.fullmatch(r"\S+::\S+", line)
    )


def run_pytest(
    host: Host, tree: Path, cmds: Commands, paths: Sequence[str]
) -> PytestRun:
    """Run pytest over the existing paths and parse its result."""
    existing = _existing(host, tree, paths)
    if not existing:
        return PytestRun(5, (), (), "no test path exists", "")
    argv = [*cmds.pytest, "-q", "-p", "no:cacheprovider", "-rfE", *existing]
    ran = _confined(host, tree, cmds, argv)
    return parse_pytest(ran.rc, ran.text)


def run_ruff(host: Host, tree: Path, cmds: Commands, files: Sequence[str]) -> Verdict:
    """Run ruff check and format-check over the existing Python files."""
    existing = [path for path in _existing(host, tree, files) if path.endswith(".py")]
    if not existing:
        return Verdict(True)
    check = _confined(host, tree, cmds, [*cmds.ruff, "check", *existing])
    fmt = _confined(host, tree, cmds, [*cmds.ruff, "format", "--check", *existing])
    for label, ran in (("check", check), ("format", fmt)):
        if ran.rc != 0 or ran.stopped:
            return Verdict(False, f"ruff {label} exit {ran.rc}.\n{ran.text[-900:]}")
    return Verdict(True)


def _facts(
    run: PytestRun | None, paths: Sequence[str], extra: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "pytest_exit": run.rc if run is not None else None,
        "pytest": run.summary if run is not None else "",
        "ruff": "clean",
        "paths": list(paths),
        **extra,
    }


def judge_tests(
    host: Host,
    clean: Path,
    cmds: Commands,
    *,
    paths: Sequence[str],
    old_ids: Collection[str],
    changes: Sequence[Change],
) -> Checked:
    """Judge a clean checkout of the test step's commit."""
    run = run_pytest(host, clean, cmds, paths)
    red_verdict = red(run, old_ids, [change.path for change in changes])
    ruff_verdict = run_ruff(host, clean, cmds, [change.path for change in changes])
    reports = [x.report for x in (red_verdict, ruff_verdict) if not x.ok]
    verdict = Verdict(red_verdict.ok and ruff_verdict.ok, "\n".join(reports))
    facts = _facts(
        run,
        paths,
        {"failing_tests": list(run.failed)},
    )
    return Checked(verdict, facts)


def _test_facts(tests_commit: str | None, tests_files: Sequence[str]) -> dict[str, Any]:
    files = [] if tests_commit is None else list(tests_files)
    return {"match": True, "files": files}


def _replay(
    host: Host, clean: Path, cmds: Commands, tests_commit: str, differing: Sequence[str]
) -> dict[str, Any]:
    replay: PytestRun | None = None
    problem = ""
    try:
        restore(host, clean, tests_commit, differing)
        replay = run_pytest(host, clean, cmds, differing)
    except GitError as exc:
        problem = str(exc)
    try:
        restore(host, clean, "HEAD", differing)
    except GitError as exc:
        problem = "; ".join(x for x in (problem, str(exc)) if x)
    if replay is None:
        return {"exit": None, "summary": problem[:200], "failed": []}
    return {
        "exit": replay.rc,
        "summary": replay.summary,
        "failed": [*replay.failed, *replay.errors],
    }


def judge_code(
    host: Host,
    clean: Path,
    cmds: Commands,
    *,
    paths: Sequence[str],
    changes: Sequence[Change],
    tests_commit: str | None,
    tests_files: Sequence[str],
    named: Mapping[str, str],
) -> Checked:
    """Judge a clean checkout of the code or fix step's commit."""
    test_facts = _test_facts(tests_commit, tests_files)
    gone = [path for path in tests_files if not _exists(host, clean, path)]
    if gone:
        facts = _facts(None, paths, {"tests_of_step_200": test_facts})
        return Checked(
            Verdict(
                False, "Test files of the test step were deleted: " + ", ".join(gone)
            ),
            facts,
        )

    run = run_pytest(host, clean, cmds, paths)
    green_verdict = green(run)
    facts = _facts(run, paths, {"tests_of_step_200": test_facts})
    if not green_verdict.ok:
        return Checked(green_verdict, facts)

    changed_files = [
        change.path for change in changes if _exists(host, clean, change.path)
    ]
    ruff_verdict = run_ruff(host, clean, cmds, changed_files)
    if not ruff_verdict.ok:
        return Checked(ruff_verdict, facts)

    if tests_commit is not None:
        differing = changed_since(host, clean, tests_commit, tests_files)
        named_verdict = unnamed(differing, named)
        if not named_verdict.ok:
            return Checked(named_verdict, facts)
        if differing:
            original = _replay(host, clean, cmds, tests_commit, differing)
            test_facts = {
                "match": False,
                "changed": [{"file": path, "why": named[path]} for path in differing],
                "original_on_candidate": original,
            }
            facts = _facts(run, paths, {"tests_of_step_200": test_facts})
    return Checked(Verdict(True), facts)
