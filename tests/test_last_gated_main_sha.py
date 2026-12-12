"""Tests for ``scripts/last-gated-main-sha`` — the range start check.yml's lane
picker uses on a main push (the qland drift guard).

The defect it closes: the concurrency group cancels superseded main runs, so a
qland burst leaves pushes with no verdict; scoping the lane decision to
``github.event.before`` then lets a docs-only push take the docs lane while main
carries src no shard ran. So the assertions here are all about what is
*refused*: a partially-cancelled matrix, a docs-lane sha with no shards at all,
a red lint, and an unanswerable ``gh`` — each must decline to name a gated sha,
since an empty answer makes check.yml gate fully.

``gh`` is replaced at the module boundary (``_run``) with fixture JSON shaped
like the real ``gh api graphql`` response (UPPERCASE conclusions, null while a
run is in flight); ``git`` is stubbed too, except in the tests that pin the
window and ``--start`` behaviour against a real temp repo.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import yaml

from tests._script import load_script

REPO = Path(__file__).resolve().parents[1]
# The logic lives in the .py module (gr550044); the dotless name is a shim
# exec'd in place. Nothing here reads the shim in-process — testmon
# fingerprints every file a test touches and IndexErrors on a dotless name —
# it is only ever run as a subprocess.
MODULE = REPO / "scripts" / "lib" / "last_gated_main_sha.py"
SHIM = REPO / "scripts" / "last-gated-main-sha"

GATED = "aaaa111100000000000000000000000000000000"
BURST = "bbbb222200000000000000000000000000000000"
DOCS = "cccc333300000000000000000000000000000000"
OLDER = "dddd444400000000000000000000000000000000"


def _exact_suite(
    runs: list[dict[str, Any]],
    *,
    run_id: int = 42,
    attempt: int = 1,
    path: str | None = ".github/workflows/check.yml",
    event: str = "push",
) -> dict[str, Any]:
    """One check suite bound to a workflow run, as the exact query returns it."""
    return {
        "workflowRun": {
            "databaseId": run_id,
            "runAttempt": attempt,
            "event": event,
            "file": {"path": path} if path is not None else None,
        },
        "checkRuns": {"pageInfo": {"hasNextPage": False}, "nodes": runs},
    }


def _exact_graph(sha: str, suites: list[dict[str, Any]]) -> str:
    return json.dumps(
        {
            "data": {
                "repository": {
                    "object": {
                        "oid": sha,
                        "checkSuites": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": suites,
                        },
                    }
                }
            }
        }
    )


def _exact_response(
    sha: str,
    runs: list[dict[str, Any]],
    *,
    more_suites: bool = False,
    more_runs: bool = False,
) -> str:
    suite = _exact_suite(runs)
    suite["checkRuns"]["pageInfo"]["hasNextPage"] = more_runs
    graph = json.loads(_exact_graph(sha, [suite]))
    graph["data"]["repository"]["object"]["checkSuites"]["pageInfo"]["hasNextPage"] = (
        more_suites
    )
    return json.dumps(graph)


def _exact_jobs(
    runs: list[dict[str, Any]], *, run_id: int = 42, sha: str = GATED
) -> str:
    jobs = [
        {
            "name": r["name"],
            "status": str(r["status"]).lower(),
            "conclusion": str(r["conclusion"]).lower(),
            "completed_at": r["completedAt"],
            "head_sha": sha,
            "run_id": run_id,
        }
        for r in runs
    ]
    return json.dumps({"total_count": len(jobs), "jobs": jobs})


def _completed(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**r, "status": "COMPLETED"} for r in runs]


def test_exact_verdict_reads_second_parent_object_and_age_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load()
    calls = []
    runs = [{**r, "status": "COMPLETED"} for r in _shards()]

    def run(*args: str) -> str:
        calls.append(args)
        return (
            _exact_response(GATED, runs) if args[2] == "graphql" else _exact_jobs(runs)
        )

    monkeypatch.setattr(mod, "_run", run)
    facts = mod.exact_verdict(GATED)
    assert facts["candidate"] == GATED
    assert facts["candidate_state"] == "found"
    assert 0.99 < facts["age_hours"] < 1.02
    assert len(calls) == 3
    assert f"sha={GATED}" in calls[0]
    assert "object(expression:$sha)" in calls[0][-1]
    assert "history(" not in calls[0][-1]
    assert "runs/42/attempts/1/jobs" in calls[1][-1]
    assert facts["certificate"]["run_id"] == 42


@pytest.mark.parametrize(
    "change",
    ["lint-red", "shard-red", "incomplete", "cancelled", "docs-only", "five-shards"],
)
def test_exact_verdict_refuses_non_green_shape(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    mod = _load()
    runs = [{**r, "status": "COMPLETED"} for r in _shards()]
    if change == "lint-red":
        runs[-1]["conclusion"] = "FAILURE"
    elif change == "shard-red":
        runs[0]["conclusion"] = "FAILURE"
    elif change == "incomplete":
        runs[0]["status"] = "IN_PROGRESS"
    elif change == "cancelled":
        runs[0]["conclusion"] = "CANCELLED"
    elif change == "docs-only":
        runs = runs[-1:]
    else:
        runs.pop(0)
    monkeypatch.setattr(
        mod,
        "_run",
        lambda *a: (
            _exact_response(GATED, runs) if a[2] == "graphql" else _exact_jobs(runs)
        ),
    )
    facts = mod.exact_verdict(GATED)
    assert facts["candidate"] == ""
    assert facts["candidate_state"] == "release_not_green"


@pytest.mark.parametrize(
    "change", ["api", "json", "errors", "wrong-sha", "more-suites", "more-runs"]
)
def test_exact_verdict_refuses_unknown_or_truncated_response(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    mod = _load()
    runs = [{**r, "status": "COMPLETED"} for r in _shards()]
    response: str | None = _exact_response(
        OLDER if change == "wrong-sha" else GATED,
        runs,
        more_suites=change == "more-suites",
        more_runs=change == "more-runs",
    )
    if change == "api":
        response = None
    elif change == "json":
        response = "oops"
    elif change == "errors":
        response = '{"errors": [{"message": "unknown"}]}'
    monkeypatch.setattr(mod, "_run", lambda *a: response)
    facts = mod.exact_verdict(GATED)
    assert facts["candidate"] == ""
    assert facts["candidate_state"] == "unreadable"


def test_exact_verdict_unknown_completion_means_unknown_age(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load()
    runs = [{**r, "status": "COMPLETED"} for r in _shards()]
    runs[0]["completedAt"] = None
    monkeypatch.setattr(
        mod,
        "_run",
        lambda *a: (
            _exact_response(GATED, runs) if a[2] == "graphql" else _exact_jobs(runs)
        ),
    )
    facts = mod.exact_verdict(GATED)
    assert facts["candidate"] == GATED
    assert facts["age_hours"] is None


@pytest.mark.parametrize(
    "change",
    [
        "duplicate",
        "missing",
        "wrong-sha",
        "wrong-run",
        "truncated",
        "rerun-in-progress",
        "mixed-attempt",
        "wrong-workflow",
    ],
)
def test_exact_certificate_requires_distinct_complete_jobs_in_one_attempt(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    mod = _load()
    runs = [{**r, "status": "COMPLETED"} for r in _shards()]
    graph = json.loads(_exact_response(GATED, runs))
    jobs = json.loads(_exact_jobs(runs))
    if change == "duplicate":
        jobs["jobs"][0]["name"] = jobs["jobs"][1]["name"]
    elif change in ("missing", "mixed-attempt"):
        jobs["jobs"].pop(0)
        jobs["total_count"] -= 1
    elif change == "wrong-sha":
        jobs["jobs"][0]["head_sha"] = OLDER
    elif change == "wrong-run":
        jobs["jobs"][0]["run_id"] = 7
    elif change == "truncated":
        jobs["total_count"] += 1
    elif change == "rerun-in-progress":
        jobs["jobs"][0]["status"] = "in_progress"
    else:
        graph["data"]["repository"]["object"]["checkSuites"]["nodes"][0]["workflowRun"][
            "file"
        ]["path"] = ".github/workflows/other.yml"
    monkeypatch.setattr(
        mod, "_run", lambda *a: json.dumps(graph if a[2] == "graphql" else jobs)
    )
    facts = mod.exact_verdict(GATED)
    assert facts["candidate"] == ""
    assert "certificate" not in facts


@pytest.mark.parametrize("omit_file", [False, True])
@pytest.mark.parametrize("sole_candidate", [False, True])
def test_exact_certificate_handles_missing_workflow_file(
    monkeypatch: pytest.MonkeyPatch, omit_file: bool, sole_candidate: bool
) -> None:
    mod = _load()
    runs = [{**r, "status": "COMPLETED"} for r in _shards()]
    graph = json.loads(_exact_response(GATED, runs))
    suites = graph["data"]["repository"]["object"]["checkSuites"]["nodes"]
    unknown = json.loads(json.dumps(suites[0]))
    if omit_file:
        del unknown["workflowRun"]["file"]
    else:
        unknown["workflowRun"]["file"] = None
    if sole_candidate:
        suites[:] = [unknown]
    else:
        unknown["workflowRun"]["databaseId"] = 99
        unknown["checkRuns"]["nodes"] = []
        suites.append(unknown)
    monkeypatch.setattr(
        mod,
        "_run",
        lambda *a: json.dumps(graph) if a[2] == "graphql" else _exact_jobs(runs),
    )
    facts = mod.exact_verdict(GATED)
    if sole_candidate:
        assert facts["candidate"] == ""
        assert "certificate" not in facts
    else:
        assert facts["candidate"] == GATED
        assert facts["certificate"]["run_id"] == 42


def test_exact_certificate_refuses_rerun_started_during_job_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load()
    runs = [{**r, "status": "COMPLETED"} for r in _shards()]
    calls = 0

    def read(*args: str) -> str:
        nonlocal calls
        if args[2] != "graphql":
            return _exact_jobs(runs)
        calls += 1
        node = json.loads(_exact_response(GATED, runs))
        if calls > 1:
            suite = node["data"]["repository"]["object"]["checkSuites"]["nodes"][0]
            suite["workflowRun"]["runAttempt"] = 2
            suite["checkRuns"]["nodes"][0]["status"] = "IN_PROGRESS"
        return json.dumps(node)

    monkeypatch.setattr(mod, "_run", read)
    facts = mod.exact_verdict(GATED)
    assert facts["candidate"] == ""
    assert facts["candidate_state"] == "unreadable"


def test_exact_verdict_ignores_a_cancelled_sibling_suite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr492454: the release head is also a main commit, so the sha carries
    two check.yml suites — the release run (green, higher id) and the
    superseded main push the concurrency group cancelled. The chosen run is
    green; the cancelled sibling is not the verdict."""
    mod = _load()
    green = _completed(_shards())
    cancelled = _completed(_shards("CANCELLED"))
    graph = _exact_graph(
        GATED,
        [_exact_suite(cancelled, run_id=42), _exact_suite(green, run_id=43)],
    )
    monkeypatch.setattr(
        mod,
        "_run",
        lambda *a: graph if a[2] == "graphql" else _exact_jobs(green, run_id=43),
    )
    facts = mod.exact_verdict(GATED)
    assert facts["candidate_state"] == "found"
    assert facts["candidate"] == GATED
    assert facts["certificate"]["run_id"] == 43


def test_exact_verdict_red_chosen_run_is_not_rescued_by_a_green_sibling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same scoping cuts the other way: a green main suite must not
    rescue a red release run the gate actually selected."""
    mod = _load()
    green = _completed(_shards())
    red = _completed(_shards())
    red[0]["conclusion"] = "FAILURE"
    graph = _exact_graph(
        GATED, [_exact_suite(green, run_id=42), _exact_suite(red, run_id=43)]
    )
    monkeypatch.setattr(
        mod,
        "_run",
        lambda *a: graph if a[2] == "graphql" else _exact_jobs(red, run_id=43),
    )
    facts = mod.exact_verdict(GATED)
    assert facts["candidate"] == ""
    assert facts["candidate_state"] == "release_not_green"
    assert "certificate" not in facts


def test_exact_verdict_names_the_newest_check_yml_run_even_when_red(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The red-test waiver binds to the head's newest check.yml run id and
    attempt: a red (non-certifying) verdict still reports which run it
    judged; a scheduled sibling never counts as the newest run."""
    mod = _load()
    old = _completed(_shards())
    red = _completed(_shards())
    red[0]["conclusion"] = "FAILURE"
    graph = _exact_graph(
        GATED,
        [
            _exact_suite(old, run_id=42, attempt=1),
            _exact_suite(red, run_id=50, attempt=2),
            _exact_suite(old, run_id=99, attempt=1, event="schedule"),
        ],
    )
    monkeypatch.setattr(
        mod,
        "_run",
        lambda *a: graph if a[2] == "graphql" else _exact_jobs(red, run_id=50),
    )
    facts = mod.exact_verdict(GATED)
    assert facts["candidate"] == "" and facts["candidate_state"] == "release_not_green"
    assert (facts["run_id"], facts["attempt"]) == (50, 2)


def test_exact_verdict_without_a_check_yml_run_names_no_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load()
    graph = _exact_graph(
        GATED,
        [
            _exact_suite(
                _completed(_shards()), run_id=43, path=".github/workflows/nightly.yml"
            )
        ],
    )
    monkeypatch.setattr(mod, "_run", lambda *a: graph)
    facts = mod.exact_verdict(GATED)
    assert "run_id" not in facts and "attempt" not in facts


def test_exact_verdict_ignores_a_scheduled_sibling_suite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """r253: the nightly (event=schedule) attached to the release head
    because it was also main's tip at midnight. Newest run id, still in
    progress — it must not shadow the green release push run, and a red
    nightly must not read as a release red either."""
    mod = _load()
    green = _completed(_shards())
    nightly = _shards()  # IN_PROGRESS shards, newest run id
    graph = _exact_graph(
        GATED,
        [
            _exact_suite(green, run_id=42),
            _exact_suite(nightly, run_id=43, event="schedule"),
        ],
    )
    monkeypatch.setattr(
        mod,
        "_run",
        lambda *a: graph if a[2] == "graphql" else _exact_jobs(green, run_id=42),
    )
    facts = mod.exact_verdict(GATED)
    assert facts["candidate_state"] == "found"
    assert facts["certificate"]["run_id"] == 42

    red_nightly = _completed(_shards())
    red_nightly[0]["conclusion"] = "FAILURE"
    graph = _exact_graph(
        GATED,
        [
            _exact_suite(green, run_id=42),
            _exact_suite(red_nightly, run_id=43, event="schedule"),
        ],
    )
    facts = mod.exact_verdict(GATED)
    assert facts["candidate_state"] == "found"
    assert facts["certificate"]["run_id"] == 42


def test_exact_verdict_cancelled_chosen_run_is_not_green(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load()
    cancelled = _completed(_shards("CANCELLED"))
    graph = _exact_graph(GATED, [_exact_suite(cancelled, run_id=43)])
    monkeypatch.setattr(mod, "_run", lambda *a: graph)
    facts = mod.exact_verdict(GATED)
    assert facts["candidate"] == ""
    assert facts["candidate_state"] == "release_not_green"


def test_exact_verdict_no_check_yml_suite_is_not_green(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Green runs from another workflow (the nightly) do not count: no
    check.yml run means no chosen run, hence not green."""
    mod = _load()
    green = _completed(_shards())
    graph = _exact_graph(
        GATED,
        [_exact_suite(green, run_id=43, path=".github/workflows/nightly.yml")],
    )
    monkeypatch.setattr(mod, "_run", lambda *a: graph)
    facts = mod.exact_verdict(GATED)
    assert facts["candidate"] == ""
    assert facts["candidate_state"] == "release_not_green"


def test_exact_verdict_rerun_attempt_judges_only_the_latest_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-run leaves the cancelled attempt's suite beside the fresh one
    under the same run id; the certificate binds the later attempt, so the
    stale suite must not poison it."""
    mod = _load()
    cancelled = _completed(_shards("CANCELLED"))
    green = _completed(_shards())
    graph = _exact_graph(
        GATED,
        [
            _exact_suite(cancelled, run_id=43, attempt=1),
            _exact_suite(green, run_id=43, attempt=2),
        ],
    )
    monkeypatch.setattr(
        mod,
        "_run",
        lambda *a: graph if a[2] == "graphql" else _exact_jobs(green, run_id=43),
    )
    facts = mod.exact_verdict(GATED)
    assert facts["candidate_state"] == "found"
    assert facts["certificate"]["attempt"] == 2


def _load() -> ModuleType:
    # The real `.py` module directly — no copy: since gr550044 the logic
    # lives under scripts/lib/ precisely so tests never open the dotless
    # script (testmon IndexErrors fingerprinting it, gr450298/gr550044).
    return load_script("last_gated_main_sha", MODULE)


def _iso(hours_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _run_node(name: str, conclusion: str | None, hours_ago: float) -> dict[str, Any]:
    return {"name": name, "conclusion": conclusion, "completedAt": _iso(hours_ago)}


def _shards(
    conclusion: str | None = "SUCCESS",
    n: int = 6,
    *,
    hours_ago: float = 1.0,
    lint: str | None = "SUCCESS",
    family: str = "test-linux",
) -> list[dict[str, Any]]:
    """`lint` plus `n` shard-leg check-runs, as one commit's runs.

    `family` is the leg prefix: `test-linux` (the pre-me580555 gate and the
    full shape), `gate-fast` (the blocking leg since), or `soak` (advisory —
    never a verdict leg).

    Shards finish at slightly different times, as a real matrix does — spread
    backwards from `hours_ago` so the newest is exactly `hours_ago` old. The
    age of a matrix is the age of its SLOWEST member; staggering them is what
    makes that assertion mean something. Lint finishes an hour earlier than the
    first shard; `lint=None` omits it.
    """
    runs = [
        _run_node(f"{family} (3.13, {i + 1})", conclusion, hours_ago + i / 30)
        for i in range(n)
    ]
    if lint is not None:
        runs.append(_run_node("lint", lint, hours_ago + 1.0))
    return runs


def _commit(oid: str, runs: list[dict[str, Any]]) -> dict[str, Any]:
    """A GraphQL history node: runs sit in one check suite beside an unrelated
    app's empty one, as on GitHub."""
    return {
        "oid": oid,
        "checkSuites": {
            "nodes": [
                {"checkRuns": {"nodes": runs}},
                {"checkRuns": {"nodes": []}},
            ]
        },
    }


def _response(nodes: list[dict[str, Any]], more: str | None = None) -> str:
    return json.dumps(
        {
            "data": {
                "repository": {
                    "ref": {
                        "target": {
                            "history": {
                                "pageInfo": {
                                    "hasNextPage": more is not None,
                                    "endCursor": more,
                                },
                                "nodes": nodes,
                            }
                        }
                    }
                }
            }
        }
    )


def _stub(
    mod: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    checks: dict[str, list[dict[str, Any]]],
    *,
    pages: int = 1,
    calls: list[tuple[str, ...]] | None = None,
) -> None:
    """Feed a fixed first-parent walk (dict order = newest first) and a GraphQL
    history answer. With `pages` == 2 the first commit is on page one and the
    rest on page two (cursor `"1"`)."""
    order = list(checks)
    nodes = [_commit(sha, checks[sha]) for sha in order]
    chunks = [nodes] if pages == 1 else [nodes[:1], nodes[1:]]

    def fake_run(*args: str) -> str | None:
        if calls is not None:
            calls.append(args)
        if args[0] != "gh":
            return "\n".join(order)
        after = next((a[6:] for a in args if a.startswith("after=")), None)
        idx = int(after) if after else 0
        return _response(chunks[idx], "1" if idx + 1 < len(chunks) else None)

    monkeypatch.setattr(mod, "_run", fake_run)


def _stub_raw(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch, gh_out: str | None
) -> None:
    """Fixed first-parent walk of [GATED]; `gh` answers `gh_out` verbatim."""

    def fake_run(*args: str) -> str | None:
        return GATED if args[0] != "gh" else gh_out

    monkeypatch.setattr(mod, "_run", fake_run)


def test_all_shards_green_is_the_gated_sha(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    _stub(mod, monkeypatch, {GATED: _shards()})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_partially_cancelled_matrix_is_not_a_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One green shard beside five cancelled ones is the exact state a burst
    produces. Counting it would hand check.yml a range start that skips
    everything the cancelled shards never ran."""
    mod = _load()
    mixed = _shards("CANCELLED")
    mixed[0]["conclusion"] = "SUCCESS"
    _stub(mod, monkeypatch, {BURST: mixed, GATED: _shards()})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_cancelled_runs_do_not_veto_a_verdict_on_the_same_sha(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """gr495187: a release cut's sha is a main sha, so the release gate's
    check-runs land beside whatever the main push left — under the slim
    lane that is a displaced pending run's CANCELLED lint. Cancelled runs
    are dropped before the verdict rule; otherwise a burst could leave
    every release/nightly-verified sha disqualified and starve the drift
    guard."""
    mod = _load()
    runs = _shards() + [
        _run_node("lint", "CANCELLED", 0.5),
        _run_node("test-linux (3.13, 3)", "CANCELLED", 0.5),
    ]
    _stub(mod, monkeypatch, {GATED: runs})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_the_slim_push_lanes_skipped_matrix_does_not_veto_a_gate_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A main push takes the slim lane: green lint plus one bare SKIPPED
    `test-linux` (the matrix never expanded). A gate dispatch on the same
    sha must still count; before the fix the bare name failed the shard
    regex and no main sha could ever be gated."""
    mod = _load()
    runs = _shards() + [
        _run_node("lint", "SUCCESS", 0.5),
        _run_node("test-linux", "SKIPPED", 0.5),
    ]
    _stub(mod, monkeypatch, {GATED: runs})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_a_skipped_only_suite_is_not_a_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Dropping skipped runs must not create verdicts: the slim push alone
    (lint green, matrix skipped) has no shards and is walked past."""
    mod = _load()
    slim = [_run_node("lint", "SUCCESS", 0.5), _run_node("test-linux", "SKIPPED", 0.5)]
    _stub(mod, monkeypatch, {BURST: slim, GATED: _shards()})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_a_fully_cancelled_suite_is_still_not_a_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Dropping cancelled runs must not create verdicts: a sha whose only
    suite was displaced has no runs left at all — still not green."""
    mod = _load()
    _stub(mod, monkeypatch, {BURST: _shards("CANCELLED"), GATED: _shards()})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_age_hours_ignores_the_cancelled_runs_it_drops(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The verdict's age is its own jobs', not a displaced run's — a
    cancelled run stamped minutes ago must not make a 30 h verdict read
    fresh."""
    mod = _load()
    runs = _shards(hours_ago=30.0) + [_run_node("lint", "CANCELLED", 0.1)]
    _stub(mod, monkeypatch, {GATED: runs})
    assert mod.main(["--age-hours"]) == 0
    assert abs(float(capsys.readouterr().out.strip()) - 30.0) < 0.2


def test_docs_lane_sha_has_no_shards_and_is_walked_past(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A docs-only push runs `lint` + `test-docs`, no `test-linux` at all. An
    empty shard list is not unanimous success — it is no verdict."""
    mod = _load()
    docs = [_run_node("lint", "SUCCESS", 1), _run_node("test-docs", "SUCCESS", 1)]
    _stub(mod, monkeypatch, {DOCS: docs, GATED: _shards()})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_red_lint_with_green_shards_is_not_a_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    _stub(mod, monkeypatch, {BURST: _shards(lint="FAILURE"), GATED: _shards()})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_missing_lint_run_is_not_a_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    _stub(mod, monkeypatch, {BURST: _shards(lint=None), GATED: _shards()})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_five_green_shards_are_not_enough(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    _stub(mod, monkeypatch, {BURST: _shards(n=5), GATED: _shards()})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_gate_fast_legs_green_is_the_gated_sha(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """me580555: the blocking leg of the new gate shape is `gate-fast`; a
    complete green gate-fast set is a verdict exactly as test-linux was."""
    mod = _load()
    _stub(mod, monkeypatch, {GATED: _shards(family="gate-fast")})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_one_red_gate_fast_leg_disqualifies(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    fast = _shards(family="gate-fast")
    fast[2]["conclusion"] = "FAILURE"
    _stub(mod, monkeypatch, {BURST: fast, GATED: _shards()})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_a_missing_gate_fast_shard_is_not_a_verdict() -> None:
    fast = _shards(family="gate-fast", n=10)
    del fast[4]
    assert not _load().is_green(fast)


def test_a_red_soak_leg_never_vetoes_a_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`soak` legs are advisory — red soak is debt (`release.soak_red`),
    never a veto. Green gate-fast legs stay a verdict beside a failed soak
    matrix."""
    mod = _load()
    runs = (
        _shards(family="gate-fast")
        + [_run_node(f"soak (3.13, {i})", "FAILURE", 0.5) for i in range(1, 6)]
        + [_run_node("verdict-soak", "FAILURE", 0.5)]
    )
    _stub(mod, monkeypatch, {GATED: runs})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED
    assert mod.is_green(runs)


def test_exact_verdict_accepts_the_gate_fast_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The `{lint, gate-fast (3.13, 1..N)}` job set certifies; a failed soak
    leg in the same attempt is excluded from `required` and cannot veto."""
    mod = _load()
    runs = _completed(_shards(n=10, family="gate-fast"))
    runs.append(
        {
            "name": "soak (3.13, 1)",
            "status": "COMPLETED",
            "conclusion": "FAILURE",
            "completedAt": runs[0]["completedAt"],
        }
    )
    monkeypatch.setattr(
        mod,
        "_run",
        lambda *a: (
            _exact_response(GATED, runs) if a[2] == "graphql" else _exact_jobs(runs)
        ),
    )
    facts = mod.exact_verdict(GATED)
    assert facts["candidate"] == GATED
    assert facts["candidate_state"] == "found"


def test_verdict_age_hours_counts_gate_fast_legs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A gate-fast verdict is as old as its slowest gate-fast leg."""
    mod = _load()
    _stub(mod, monkeypatch, {GATED: _shards(family="gate-fast", hours_ago=20.0)})
    assert mod.main(["--age-hours"]) == 0
    assert abs(float(capsys.readouterr().out.strip()) - 20.0) < 0.2


def test_nightly_shape_all_green_counts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A sha the nightly also ran carries 2 lint + 3.13 and 3.12 legs on top of
    the gate's. Every PRESENT family x Python group must form a complete
    1..N set — a partial group disqualifies, pinned by
    test_an_incomplete_python_family_is_not_rescued below."""
    mod = _load()
    nightly = (
        _shards(n=10)
        + [_run_node(f"test-linux (3.12, {i})", "SUCCESS", 2) for i in range(1, 11)]
        + [_run_node("lint", "SUCCESS", 2)]
    )
    _stub(mod, monkeypatch, {GATED: nightly})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_an_incomplete_python_family_is_not_rescued_by_a_complete_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pin for the ``all(...)`` in _shard_sets_complete: a complete green
    3.13 matrix beside a partial green 3.12 one (4 of 10 legs) is NOT a
    verdict — the 3.12 legs that never ran leave src ungated."""
    mod = _load()
    partial = _shards(n=10) + [
        _run_node(f"test-linux (3.12, {i})", "SUCCESS", 2) for i in range(1, 5)
    ]
    assert not mod.is_green(partial)
    _stub(mod, monkeypatch, {BURST: partial, GATED: _shards()})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_one_red_nightly_leg_disqualifies_the_sha(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    nightly = _shards(n=10)
    nightly[9]["conclusion"] = "FAILURE"
    _stub(mod, monkeypatch, {BURST: nightly, GATED: _shards()})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


@pytest.mark.parametrize("n", [6, 10, 12])
def test_any_planned_shard_count_complete_and_green_is_a_verdict(n: int) -> None:
    assert _load().is_green(_shards(n=n))


@pytest.mark.parametrize("n", [6, 10, 12])
def test_incomplete_or_cancelled_matrix_is_not_a_verdict(n: int) -> None:
    mod = _load()
    missing = _shards(n=n)
    del missing[n // 2]  # one shard never reported
    assert not mod.is_green(missing)
    cancelled = _shards(n=n)
    cancelled[0]["conclusion"] = "CANCELLED"
    assert not mod.is_green(cancelled)
    # a count the planner cannot emit (7 of a 10 matrix) is not enough
    assert not mod.is_green(_shards(n=7))


@pytest.mark.parametrize("change", ["complete", "missing-shard", "cancelled-shard"])
def test_exact_verdict_ten_shard_matrix(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    mod = _load()
    runs = _completed(_shards(n=10))
    if change == "missing-shard":
        runs = [r for r in runs if r["name"] != "test-linux (3.13, 4)"]
    elif change == "cancelled-shard":
        runs[3]["conclusion"] = "CANCELLED"
    monkeypatch.setattr(
        mod,
        "_run",
        lambda *a: (
            _exact_response(GATED, runs) if a[2] == "graphql" else _exact_jobs(runs)
        ),
    )
    facts = mod.exact_verdict(GATED)
    if change == "complete":
        assert facts["candidate"] == GATED
        assert facts["candidate_state"] == "found"
    else:
        assert facts["candidate"] == ""
        assert facts["candidate_state"] == "release_not_green"


def test_in_flight_run_is_not_a_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A still-running shard reports `conclusion: null`."""
    mod = _load()
    running = _shards()
    running[2]["conclusion"] = None
    running[2]["completedAt"] = None
    _stub(mod, monkeypatch, {BURST: running, GATED: _shards()})
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_nothing_gated_in_the_window_is_exit_two_and_empty(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """ "Looked, found none" is exit 2 with empty stdout — empty is still what
    makes check.yml gate fully, but the exit code tells the drift guard this is
    an answer and not an outage."""
    mod = _load()
    docs = [_run_node("lint", "SUCCESS", 1)]
    _stub(mod, monkeypatch, {BURST: _shards("CANCELLED"), DOCS: docs})
    assert mod.main([]) == 2
    assert capsys.readouterr().out == ""


def test_exit_two_also_in_age_mode(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    _stub(mod, monkeypatch, {BURST: _shards("CANCELLED"), DOCS: _shards(n=0)})
    assert mod.main(["--age-hours"]) == 2
    assert capsys.readouterr().out == ""


def test_no_check_suites_anywhere_is_blind_not_none_green(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A token without checks:read gets commits with empty `checkSuites`. That
    is "could not look" (exit 0, empty), never "none gated" (exit 2): the drift
    guard must not refuse on a blind lookup."""
    mod = _load()
    blind: list[dict[str, Any]] = [
        {"oid": BURST, "checkSuites": {"nodes": []}},
        {"oid": GATED},  # key absent altogether
    ]

    def fake_run(*args: str) -> str | None:
        return f"{BURST}\n{GATED}" if args[0] != "gh" else _response(blind)

    monkeypatch.setattr(mod, "_run", fake_run)
    assert mod.lookup("HEAD", 500, 48)[0] == mod.UNKNOWN
    assert mod.main(["--age-hours"]) == 0
    assert capsys.readouterr().out == ""
    assert mod.main([]) == 0
    assert capsys.readouterr().out == ""


def test_suites_present_but_none_green_is_still_none_green(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One suite on one commit is enough to trust the answer: the lookup could
    read checks, and nothing was green."""
    mod = _load()
    mixed = [
        {"oid": BURST, "checkSuites": {"nodes": []}},
        _commit(GATED, _shards("CANCELLED")),
    ]

    def fake_run(*args: str) -> str | None:
        return f"{BURST}\n{GATED}" if args[0] != "gh" else _response(mixed)

    monkeypatch.setattr(mod, "_run", fake_run)
    assert mod.lookup("HEAD", 500, 48)[0] == mod.NONE_GREEN
    assert mod.main([]) == 2


def test_suites_listed_but_no_runs_anywhere_is_blind(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """gr549328: an identity can be shown the suites and none of their runs.
    Blindness is "no check run visible on any commit", not "no suite"; such a
    window is unknowable (exit 0, empty), never none-gated (exit 2)."""
    mod = _load()
    hollow: list[dict[str, Any]] = [
        {"oid": BURST, "checkSuites": {"nodes": [{"checkRuns": {"nodes": []}}]}},
        {"oid": GATED, "checkSuites": {"nodes": [{"checkRuns": {"nodes": []}}, {}]}},
    ]

    def fake_run(*args: str) -> str | None:
        return f"{BURST}\n{GATED}" if args[0] != "gh" else _response(hollow)

    monkeypatch.setattr(mod, "_run", fake_run)
    diag: dict[str, Any] = {}
    assert mod.lookup("HEAD", 500, 48, diag)[0] == mod.UNKNOWN
    assert diag["with_suites"] == 2 and diag["with_runs"] == 0
    assert diag["status"].startswith("unknown (blind")
    assert mod.main(["--age-hours"]) == 0
    assert capsys.readouterr().out == ""


def test_diag_prints_one_stderr_line_of_counts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    mixed = [
        {"oid": BURST, "checkSuites": {"nodes": []}},
        _commit(GATED, _shards("CANCELLED")),
    ]

    def fake_run(*args: str) -> str | None:
        return f"{BURST}\n{GATED}" if args[0] != "gh" else _response(mixed)

    monkeypatch.setattr(mod, "_run", fake_run)
    assert mod.main(["--diag"]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    [line] = err.splitlines()
    assert line.startswith(
        "last-gated-main-sha: status=none local=2 fetched=2 with_suites=1 "
        "with_runs=1 matched=2 runs: "
    )
    assert "test-linux (3.13, 1)=CANCELLED" in line and "lint=SUCCESS" in line
    # without the flag stderr stays quiet
    assert mod.main([]) == 2
    assert capsys.readouterr().err == ""


def test_exit_two_needs_every_page_the_walk_needed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failure on page two, after a clean page one with nothing green, is
    unknowable (exit 0), not "found none"."""
    mod = _load()
    nodes = [_commit(BURST, _shards("CANCELLED"))]

    def fake_run(*args: str) -> str | None:
        if args[0] != "gh":
            return f"{BURST}\n{GATED}"
        if any(a.startswith("after=") for a in args):
            return None
        return _response(nodes, more="1")

    monkeypatch.setattr(mod, "_run", fake_run)
    assert mod.main([]) == 0
    assert capsys.readouterr().out == ""


def test_unresolvable_start_is_unknowable_not_none(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()

    def fake_run(*args: str) -> str | None:
        return None if args[0] == "git" else _response([])

    monkeypatch.setattr(mod, "_run", fake_run)
    assert mod.main(["--start", "no-such-ref"]) == 0
    assert capsys.readouterr().out == ""


def test_graphql_errors_are_unknowable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A response carrying `errors` is "we don't know", even when partial data
    came back alongside it."""
    mod = _load()
    good = json.loads(_response([_commit(GATED, _shards())]))
    good["errors"] = [{"message": "Something went wrong"}]
    _stub_raw(mod, monkeypatch, json.dumps(good))
    assert mod.main([]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "gh_out",
    [
        None,
        "",
        "not json",
        "[]",
        '{"data": null}',
        '{"data": {"repository": {"ref": null}}}',
        '{"data": {"repository": {"ref": {"target": {"history": {"nodes": 3}}}}}}',
    ],
)
def test_unusable_gh_answers_print_nothing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    gh_out: str | None,
) -> None:
    mod = _load()
    _stub_raw(mod, monkeypatch, gh_out)
    assert mod.main([]) == 0
    assert capsys.readouterr().out == ""
    assert mod.main(["--age-hours"]) == 0
    assert capsys.readouterr().out == ""


def test_pagination_finds_a_green_sha_on_page_two(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    calls: list[tuple[str, ...]] = []
    _stub(
        mod,
        monkeypatch,
        {BURST: _shards("CANCELLED"), GATED: _shards()},
        pages=2,
        calls=calls,
    )
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED
    gh_calls = [c for c in calls if c[0] == "gh"]
    assert len(gh_calls) == 2
    assert "after=1" not in gh_calls[0]
    assert "after=1" in gh_calls[1]


def test_green_on_first_page_stops_paging(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    calls: list[tuple[str, ...]] = []
    _stub(
        mod,
        monkeypatch,
        {GATED: _shards(), BURST: _shards("CANCELLED")},
        pages=2,
        calls=calls,
    )
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED
    assert len([c for c in calls if c[0] == "gh"]) == 1


def test_older_green_does_not_win_over_an_unfetched_newer_commit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Page one covers only the second-newest local sha; the newest (green) is
    on page two. The walk must wait for it, not settle for the older one."""
    mod = _load()
    nodes = [_commit(OLDER, _shards()), _commit(GATED, _shards())]

    def fake_run(*args: str) -> str | None:
        if args[0] != "gh":
            return f"{GATED}\n{OLDER}"
        if any(a.startswith("after=") for a in args):
            return _response([nodes[1]])
        return _response([nodes[0]], more="1")

    monkeypatch.setattr(mod, "_run", fake_run)
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_page_cap_follows_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never more than ceil(limit / 100) pages, even if GitHub says more."""
    mod = _load()
    calls: list[tuple[str, ...]] = []

    def fake_run(*args: str) -> str | None:
        calls.append(args)
        page = [_commit(OLDER, _shards("CANCELLED"))]  # suites readable, none green
        return GATED if args[0] != "gh" else _response(page, more="x")

    monkeypatch.setattr(mod, "_run", fake_run)
    # Cut by the cap with nothing green in what was covered: still "looked,
    # found none" (exit 2) — the whole bounded window was looked at.
    assert mod.main([]) == 2
    assert len([c for c in calls if c[0] == "gh"]) == 5
    calls.clear()
    assert mod.main(["--limit", "100"]) == 2
    assert len([c for c in calls if c[0] == "gh"]) == 1


def test_sha_absent_from_main_history_is_walked_past(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--start` on a branch: its local-only commits are not in main's history
    and so are not green; the walk continues down to a main sha."""
    mod = _load()

    def fake_run(*args: str) -> str | None:
        if args[0] != "gh":
            return f"{DOCS}\n{GATED}"
        return _response([_commit(GATED, _shards())])

    monkeypatch.setattr(mod, "_run", fake_run)
    assert mod.main(["--start", "feature"]) == 0
    assert capsys.readouterr().out.strip() == GATED


def test_the_query_is_batched_graphql_with_a_since_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load()
    calls: list[tuple[str, ...]] = []
    _stub(mod, monkeypatch, {GATED: _shards()}, calls=calls)
    assert mod.main(["--hours", "6"]) == 0
    git_call = next(c for c in calls if c[0] == "git")
    gh_call = next(c for c in calls if c[0] == "gh")
    assert gh_call[:3] == ("gh", "api", "graphql")
    assert "owner={owner}" in gh_call and "name={repo}" in gh_call
    since = next(a for a in gh_call if a.startswith("since="))[6:]
    age = datetime.now(UTC) - datetime.fromisoformat(since)
    assert abs(age.total_seconds() / 3600 - 6) < 0.1
    assert f"--since={since}" in git_call


def test_limit_bounds_the_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load()
    seen: list[tuple[str, ...]] = []

    def fake_run(*args: str) -> str | None:
        seen.append(args)
        return "" if args[0] != "gh" else None

    monkeypatch.setattr(mod, "_run", fake_run)
    assert mod.main(["--limit", "3", "--start", "deadbeef"]) == 0
    assert seen[0][:3] == ("git", "rev-list", "--first-parent")
    assert "-n3" in seen[0] and seen[0][-1] == "deadbeef"


def test_default_bound_is_48h_and_500_commits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load()
    assert (mod.WINDOW_HOURS, mod.MAX_COMMITS) == (48, 500)
    seen: list[tuple[str, ...]] = []

    def fake_run(*args: str) -> str | None:
        seen.append(args)
        return ""

    monkeypatch.setattr(mod, "_run", fake_run)
    assert mod.main([]) == 0
    assert "-n500" in seen[0]
    since = next(a for a in seen[0] if a.startswith("--since="))[8:]
    age = datetime.now(UTC) - datetime.fromisoformat(since)
    assert abs(age.total_seconds() / 3600 - 48) < 0.1


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help_prints_the_docstring(
    capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    mod = _load()
    assert mod.main([flag]) == 0
    out = capsys.readouterr().out
    assert "newest `completedAt` across the chosen sha's `lint` + `test-linux`" in out
    assert "Empty output means unknowable" in out
    assert "never refuses" in out
    assert "exit 2, empty" in out and "not a crash" in out


# -- the shard counts are chosen by scripts/ci-shard-plan; the constant follows


def test_gate_shard_counts_match_ci_shard_plan() -> None:
    """GATE_SHARD_COUNTS covers scripts/ci-shard-plan's fixed count (plus the
    widths shas inside its window can still carry: 6 pre-gr492653, 12 pre the
    2026-10-23 fixed-10 switch), and check.yml's matrix and
    `pytest --shard K/N` denominator both read the plan job's output. A new
    emitted count reddens this until the constant follows."""
    mod = _load()
    # Subprocess, not an in-process load: ci-shard-plan is dotless and
    # testmon fingerprints every file a test touches (gr550044). Parsing
    # the emitted `n=` pins the count the workflow actually consumes.
    env = {k: v for k, v in os.environ.items() if k != "FORCE_SHARDS"}
    out = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "ci-shard-plan")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=True,
    ).stdout
    emitted = re.search(r"^n=(\d+)$", out, re.M)
    assert emitted and int(emitted.group(1)) in mod.GATE_SHARD_COUNTS
    wf = yaml.safe_load(
        (REPO / ".github" / "workflows" / "check.yml").read_text(encoding="utf-8")
    )
    job = wf["jobs"]["test-linux"]
    assert "shard_list" in job["strategy"]["matrix"]["shard"]
    runs = [s.get("run", "") for s in job["steps"] if isinstance(s, dict)]
    assert any(
        "--shard ${{ matrix.shard }}/${{ needs.plan.outputs.shards }}" in r
        for r in runs
    )


# -- check.yml: release/** trigger and concurrency ---------------------------


def _eval_gha(expr: str, **github: str) -> object:
    """Evaluate the `${{ … }}` subset check.yml's concurrency block uses.

    `&&`/`||`/`!` map to Python's and/or/not (same short-circuit value
    semantics for these string/bool operands); `startsWith` and `format` are
    the two functions in play.
    """
    py = expr.strip().replace("&&", " and ").replace("||", " or ")
    py = re.sub(r"!(?!=)", " not ", py)
    env = {
        "github": SimpleNamespace(**github),
        "inputs": SimpleNamespace(full=""),
        "startsWith": lambda s, p: s.startswith(p),
        "format": lambda f, *a: f.format(*a),
    }
    return eval(py, {"__builtins__": {}}, env)


def _render(template: str, **github: str) -> str:
    return re.sub(
        r"\$\{\{(.*?)\}\}",
        lambda m: str(_eval_gha(m.group(1), **github)),
        template,
    )


def _check_yml() -> dict[Any, Any]:
    wf = yaml.safe_load(
        (REPO / ".github" / "workflows" / "check.yml").read_text(encoding="utf-8")
    )
    assert isinstance(wf, dict)
    return wf


def test_check_yml_runs_on_release_pushes_too() -> None:
    wf = _check_yml()
    triggers = wf["on"] if "on" in wf else wf[True]  # PyYAML reads bare `on` as True
    branches = triggers["push"]["branches"]
    assert {"main", "ci/**", "release/**"} <= set(branches)


def test_check_yml_concurrency_release_cancels_per_branch() -> None:
    """Release train §3: one group per release branch, cancel-in-progress —
    only the newest head can deploy, so a fix push cancels the superseded
    run. Main and the nightly stay never-cancelled."""
    conc = _check_yml()["concurrency"]
    sha = "f" * 40

    def show(ref: str, event: str = "push") -> tuple[str, object]:
        gh = {"workflow": "check", "ref": ref, "sha": sha, "event_name": event}
        return (
            _render(conc["group"], **gh),
            _eval_gha(conc["cancel-in-progress"].strip("${} "), **gh),
        )

    main_group, main_cancel = show("refs/heads/main")
    assert main_group == "check-refs/heads/main-gate"  # shared: no sha suffix
    assert sha not in main_group
    assert main_cancel is False
    rel_group, rel_cancel = show("refs/heads/release/r3")
    assert rel_group == "check-refs/heads/release/r3-gate"  # per branch, not per sha
    assert rel_cancel is True
    # ci/** keeps cancelling a superseded run; the nightly never cancels.
    ci_group, ci_cancel = show("refs/heads/ci/x")
    assert sha not in ci_group
    assert ci_cancel is True
    assert show("refs/heads/main", "schedule")[1] is False


def test_check_yml_failed_first_gates_the_release_matrix() -> None:
    """Release train §3 wiring: `plan` emits failed_ids on release pushes
    only; `failed-first` re-runs those node ids, unsharded, before the
    matrix; `test-linux` needs it and tolerates only success|skipped."""
    wf = _check_yml()
    plan = wf["jobs"]["plan"]
    assert plan["outputs"]["failed_ids"] == "${{ steps.failed.outputs.failed_ids }}"
    step = next(s for s in plan["steps"] if s.get("id") == "failed")
    assert step["if"] == "startsWith(github.ref, 'refs/heads/release/')"
    assert "ci-failed-first" in step["run"]

    ff = wf["jobs"]["failed-first"]
    assert ff["needs"] == "plan"
    assert ff["if"] == "needs.plan.outputs.failed_ids != ''"
    assert ff["services"]["postgres"]["image"] == "pgvector/pgvector:pg17"
    runs = "\n".join(s.get("run", "") for s in ff["steps"])
    assert "pytest" in runs and "--shard" not in runs
    # A stale id defers to the matrix instead of redding the job: the
    # --collect-only pass plus pytest's exit 4/5 exit 0 here.
    assert "--collect-only" in runs and "$rc -eq 4" in runs

    tl = wf["jobs"]["test-linux"]
    assert "failed-first" in tl["needs"]
    cond = tl["if"]
    # !cancelled(), not always(): a superseded release run must not still
    # fan out 10 shards after cancel-in-progress kills it.
    assert "always()" not in cond
    assert "!cancelled()" in cond
    assert "needs.failed-first.result == 'success'" in cond
    assert "needs.failed-first.result == 'skipped'" in cond
    # plan's own failure must still skip the matrix.
    assert "needs.plan.result == 'success'" in cond


def test_check_yml_release_push_never_takes_a_delta_range() -> None:
    steps = _check_yml()["jobs"]["plan"]["steps"]
    run = next(s["run"] for s in steps if s.get("id") == "shape")
    assert "refs/heads/release/*" in run
    branch = run[run.index("refs/heads/release/*") :]
    assert branch.split("fi ;;")[0].count('range=""') == 1


def test_check_yml_main_push_takes_the_slim_lane() -> None:
    """gr495187 / Reto 2026-10-23: a push to main runs plan + lint (+ the docs
    lane for docs-only deltas); the shard matrix is reserved for ci/**,
    release/**, the nightly and `full` dispatches. Pins the wiring: the
    `shape` step sets lint_only on refs/heads/main, `plan` exposes it, and
    `test-linux` honours it."""
    wf = _check_yml()
    job = wf["jobs"]["plan"]
    run = next(s["run"] for s in job["steps"] if s.get("id") == "shape")
    assert re.search(r"GITHUB_REF\"?\s*==\s*refs/heads/main.*lint_only=true", run)
    assert job["outputs"]["lint_only"] == "${{ steps.shape.outputs.lint_only }}"
    assert "lint_only" in wf["jobs"]["test-linux"]["if"]


# -- nightly coverage DB producer ---------------------------------------


def test_check_yml_nightly_produces_the_coverage_db() -> None:
    """The measured tier's producer (gr8889226): a sharded nightly matrix runs
    the suite with per-test contexts and records per-shard receipts, then a
    final `coverage-db` job combines them and uploads `precis-coverage-db`
    ONLY when complete (`precis-coverage-db-partial` otherwise)."""
    wf = _check_yml()
    shard_job = wf["jobs"]["coverage-db-shard"]
    assert "needs.plan.outputs.full == 'true'" in str(shard_job["if"])
    assert shard_job["strategy"]["fail-fast"] is False
    shard_runs = "\n".join(
        s.get("run", "") for s in shard_job["steps"] if isinstance(s, dict)
    )
    assert "--cov-context=test" in shard_runs
    assert "--write-shard-meta" in shard_runs
    shard_upload = next(
        s
        for s in shard_job["steps"]
        if str(s.get("uses", "")).startswith("actions/upload-artifact")
    )
    assert shard_upload["with"]["name"].startswith("coverage-db-shard-")
    assert shard_upload["with"]["include-hidden-files"] is True

    job = wf["jobs"]["coverage-db"]
    assert "coverage-db-shard" in job["needs"]
    assert "needs.plan.outputs.full == 'true'" in str(job["if"])
    runs = "\n".join(s.get("run", "") for s in job["steps"] if isinstance(s, dict))
    assert "coverage_manifest.py" in runs and "--combine" in runs
    uploads = [
        s
        for s in job["steps"]
        if str(s.get("uses", "")).startswith("actions/upload-artifact")
    ]
    by_name = {u["with"]["name"]: u for u in uploads}
    assert {"precis-coverage-db", "precis-coverage-db-partial"} <= set(by_name)
    usable = by_name["precis-coverage-db"]
    partial = by_name["precis-coverage-db-partial"]
    assert "steps.combine.outputs.complete == 'true'" in str(usable["if"])
    assert "steps.combine.outputs.complete != 'true'" in str(partial["if"])
    for u in (usable, partial):
        assert ".coverage.precis.json" in u["with"]["path"]
        # Both paths are dotfiles: without this the upload finds nothing.
        assert u["with"]["include-hidden-files"] is True


# -- real git: the window and --start --------------------------------------


def _git(repo: Path, *args: str, when: datetime | None = None) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    if when is not None:
        stamp = when.strftime("%Y-%m-%dT%H:%M:%SZ")
        env |= {"GIT_COMMITTER_DATE": stamp, "GIT_AUTHOR_DATE": stamp}
    cp = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    return cp.stdout.strip()


def _history(repo: Path, ages_hours: list[float]) -> list[str]:
    """A linear temp repo, one commit per age; returns shas newest first.
    `ages_hours` must be given newest first."""
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    shas = []
    for i, age in reversed(list(enumerate(ages_hours))):
        when = datetime.now(UTC) - timedelta(hours=age)
        _git(repo, "commit", "-q", "--allow-empty", "-m", f"c{i}", when=when)
        shas.append(_git(repo, "rev-parse", "HEAD"))
    return shas[::-1]


def _real_git_stub(
    mod: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    checks: dict[str, list[dict[str, Any]]],
) -> None:
    """Real `git` against the cwd; `gh` answers all of `checks` as main's
    history regardless of `since` (the cutoff is git's job here)."""
    real = mod._run

    def fake_run(*args: str) -> str | None:
        if args[0] == "git":
            return real(*args)
        return _response([_commit(s, r) for s, r in checks.items()])

    monkeypatch.setattr(mod, "_run", fake_run)


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_commit_older_than_the_window_is_not_considered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A green sha 60 h old is outside the 48 h window — empty, not stale."""
    mod = _load()
    newest, old = _history(tmp_path, [1.0, 60.0])
    monkeypatch.chdir(tmp_path)
    _real_git_stub(mod, monkeypatch, {newest: _shards("CANCELLED"), old: _shards()})
    assert mod.main([]) == 2
    assert capsys.readouterr().out == ""
    # ...and the window is a knob.
    assert mod.main(["--hours", "100"]) == 0
    assert capsys.readouterr().out.strip() == old


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("flags", [[], ["--age-hours"]])
def test_empty_local_window_is_nothing_to_judge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    """Every commit older than --hours: nothing to judge, exit 0 and empty —
    not exit 2, which would refuse a ship on a repo that simply is quiet."""
    mod = _load()
    (only,) = _history(tmp_path, [10.0])
    monkeypatch.chdir(tmp_path)
    _real_git_stub(mod, monkeypatch, {only: _shards("CANCELLED")})
    assert mod.main(["--hours", "2", *flags]) == 0
    assert capsys.readouterr().out == ""
    assert mod.main(["--hours", "20", *flags]) == 2


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_start_at_an_older_commit_skips_newer_shas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load()
    newest, middle, oldest = _history(tmp_path, [1.0, 5.0, 9.0])
    monkeypatch.chdir(tmp_path)
    _real_git_stub(
        mod,
        monkeypatch,
        {newest: _shards(), middle: _shards("CANCELLED"), oldest: _shards()},
    )
    assert mod.main([]) == 0
    assert capsys.readouterr().out.strip() == newest
    assert mod.main(["--start", middle]) == 0
    assert capsys.readouterr().out.strip() == oldest


@pytest.mark.skipif(sys.platform == "win32", reason="stub gh is a POSIX sh script")
def test_missing_gh_is_silent_and_exits_zero(tmp_path: Path) -> None:
    stub = tmp_path / "gh"
    stub.write_text("#!/bin/sh\nexit 4\n", encoding="utf-8")
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}"}
    cp = subprocess.run(
        [sys.executable, str(SHIM), "--limit", "2"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
        timeout=60,
    )
    assert cp.returncode == 0
    assert cp.stdout == ""


# ── --age-hours: the number scripts/ship --quick refuses past ───────────────
#
# Reto 2026-09-30, "a day or two" → warn at 24h, refuse at 48h. These pin the
# arithmetic and, more importantly, the direction of every unknown: a drift
# guard that refuses on a lookup it could not answer would let a GitHub outage
# stop the whole fleet from landing, which is worse than the ungated main it
# is guarding against.


def test_age_hours_reports_the_newest_verdict_age(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    # Newest stamp is the first shard's: 30 h old (lint finished an hour before).
    _stub(mod, monkeypatch, {GATED: _shards(hours_ago=30.0)})
    assert mod.main(["--age-hours"]) == 0
    assert abs(float(capsys.readouterr().out.strip()) - 30.0) < 0.2


def test_age_is_the_slowest_job_not_the_fastest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The gate is not done until its last job reports. Taking the oldest stamp
    would age the verdict by however long the slowest job took and could tip a
    healthy main over the refusal line."""
    mod = _load()
    runs = _shards(hours_ago=50.0)
    runs[0]["completedAt"] = _iso(2.0)
    _stub(mod, monkeypatch, {GATED: runs})
    assert mod.main(["--age-hours"]) == 0
    assert abs(float(capsys.readouterr().out.strip()) - 2.0) < 0.2


def test_age_counts_lint_when_it_finishes_last(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    runs = _shards(hours_ago=30.0, lint=None) + [_run_node("lint", "SUCCESS", 4.0)]
    _stub(mod, monkeypatch, {GATED: runs})
    assert mod.main(["--age-hours"]) == 0
    assert abs(float(capsys.readouterr().out.strip()) - 4.0) < 0.2


def test_age_ignores_runs_outside_the_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A fresher unrelated check-run (a bot, say) does not make the verdict
    younger."""
    mod = _load()
    runs = _shards(hours_ago=30.0) + [_run_node("some-bot", "SUCCESS", 0.1)]
    _stub(mod, monkeypatch, {GATED: runs})
    assert mod.main(["--age-hours"]) == 0
    assert abs(float(capsys.readouterr().out.strip()) - 30.0) < 0.2


def test_age_hours_prints_nothing_when_nothing_is_gated(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No answer, not a large one. scripts/ship reads empty as "do not refuse
    on this" — the guard only ever blocks on a number it actually has."""
    mod = _load()
    _stub(mod, monkeypatch, {BURST: _shards("CANCELLED")})
    assert mod.main(["--age-hours"]) == 2
    assert capsys.readouterr().out.strip() == ""


def test_age_hours_prints_nothing_when_gh_cannot_answer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    _stub_raw(mod, monkeypatch, None)
    assert mod.main(["--age-hours"]) == 0
    assert capsys.readouterr().out.strip() == ""


def test_an_unreadable_timestamp_is_unknown_not_older(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A green sha whose stamps will not parse ends the walk empty-handed
    rather than falling through to an older gated sha. Reporting the older
    one's age would overstate the drift and could refuse a ship that should
    have gone through."""
    mod = _load()
    unreadable = _shards()
    for r in unreadable:
        r["completedAt"] = "not-a-timestamp"
    _stub(
        mod,
        monkeypatch,
        {BURST: unreadable, GATED: _shards(hours_ago=40.0)},
    )
    assert mod.main(["--age-hours"]) == 0
    assert capsys.readouterr().out.strip() == ""


def test_age_mode_does_not_change_which_sha_counts_as_gated(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both modes walk with the same predicate; only the thing printed differs.
    A partially-cancelled matrix is no more a verdict for the drift guard than
    it is for the lane picker."""
    mod = _load()
    mixed = _shards("CANCELLED", hours_ago=3.0)
    mixed[0]["conclusion"] = "SUCCESS"
    _stub(mod, monkeypatch, {BURST: mixed, GATED: _shards(hours_ago=12.0)})
    assert mod.main(["--age-hours"]) == 0
    assert abs(float(capsys.readouterr().out.strip()) - 12.0) < 0.2
