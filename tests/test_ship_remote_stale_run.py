"""``remote_gate_wait`` waits on the deciding-set verdict (gr581652).

Each tick the poll loop asks ``scripts/ship-wait --once`` for the run's
verdict. A non-skipped soak shard can prove the gate-fast matrix has
finished. Without this evidence a live run stays pending unless a
blocking job fails. Cancellation retries the same run in place.

The function is cut out of the real ``scripts/ship`` and run under bash
with a stubbed ``gh`` on PATH and a ``scripts/ship-wait`` shim in the
scratch repo that execs the real helper under this python — no network,
no GitHub.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SHIP = Path(__file__).resolve().parents[1] / "scripts" / "ship"
SHIP_WAIT = Path(__file__).resolve().parents[1] / "scripts" / "ship-wait"


def _remote_gate_function() -> str:
    source = SHIP.read_text(encoding="utf-8")
    match = re.search(r"^remote_gate_wait\(\) \{\n.*?^\}\n", source, re.S | re.M)
    assert match, "remote_gate_wait not found in scripts/ship"
    return match.group(0)


pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the shipped bash script is POSIX-only"
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    origin.mkdir()
    repo.mkdir()
    _git(origin, "init", "--bare", "-q")
    _git(repo, "init", "-q", "-b", "test")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "README").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/ci/test")
    # The gate calls `scripts/ship-wait` relative to the repo root; the shim
    # runs the real helper under this python (no uv, no network).
    shim = repo / "scripts" / "ship-wait"
    shim.parent.mkdir()
    shim.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{SHIP_WAIT}" "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return repo


_GH_STUB = """\
#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
state = Path(os.environ["GH_STATE"])
count = int(state.read_text(encoding="utf-8")) if state.exists() else 0


def run():
    src = os.environ["GH_RUN"]
    if count and os.environ.get("GH_RUN_AFTER"):
        src = os.environ["GH_RUN_AFTER"]
    return json.loads(Path(src).read_text(encoding="utf-8"))


if args[:2] == ["run", "list"]:
    fields = []
    if "--json" in args:
        fields = args[args.index("--json") + 1].split(",")
    if "status" in fields:
        print("123" + chr(31) + run().get("status", "completed") + chr(31) + "push")
    else:
        print("123")
elif args[:2] == ["run", "rerun"]:
    state.write_text(str(count + 1), encoding="utf-8")
elif args[:2] == ["run", "view"]:
    field = args[args.index("--json") + 1]
    if field == "url":
        print("https://example.invalid/run/123")
    elif field == "jobs":
        # The --jq failure-lines query: name + ": " + conclusion for each
        # job that is not success/skipped/pending.
        for job in run().get("jobs", []):
            c = job.get("conclusion")
            if c not in ("success", "skipped", None):
                print(f"{job['name']}: {c}")
    else:
        print(json.dumps(run()))
else:
    raise SystemExit(f"unexpected gh args: {args!r}")
"""


def _job(
    name: str, status: str = "completed", conclusion: str | None = "success"
) -> dict:
    return {"name": name, "status": status, "conclusion": conclusion}


def _run_view(status: str, conclusion: str | None, jobs: list[dict]) -> dict:
    return {"status": status, "conclusion": conclusion, "jobs": jobs}


def _gate_shell() -> str:
    return (
        "set -euo pipefail\n"
        "BRANCH=test\n"
        "NOW=0\n"
        'say() { printf "%s\\n" "$*"; }\n'
        'date() { if [[ ${1:-} == +%s ]]; then printf "%s\\n" "$NOW"; else command date "$@"; fi; }\n'
        'sleep() { NOW=$((NOW + ${1:-0})); if [[ ${1:-} == 60 && -n "${GH_NEXT_POLL:-}" ]]; then mv "$GH_NEXT_POLL" "$GH_RUN"; fi; }\n'
        "_remote_gate_admit() { return 0; }\n"
        'git_network() { git "$@"; }\n' + _remote_gate_function() + "remote_gate_wait\n"
    )


def _gate(
    tmp_path: Path,
    before: dict,
    after: dict | None = None,
    *,
    next_poll: dict | None = None,
) -> tuple[subprocess.CompletedProcess[str], int]:
    """Run ``remote_gate_wait`` against the stubbed run. ``before`` is the
    ``gh run view`` JSON until a rerun lands; ``after`` (when given) is
    served from the first rerun on. A pending poll advances to
    ``next_poll`` on the same run."""
    repo = _repo(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(_GH_STUB, encoding="utf-8")
    gh.chmod(0o755)
    (tmp_path / "run.json").write_text(json.dumps(before), encoding="utf-8")
    state = tmp_path / "reruns"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GH_STATE": str(state),
        "GH_RUN": str(tmp_path / "run.json"),
        "PRECIS_REMOTE_CI_TIMEOUT_MIN": "1",
    }
    if after is not None:
        (tmp_path / "run-after.json").write_text(json.dumps(after), encoding="utf-8")
        env["GH_RUN_AFTER"] = str(tmp_path / "run-after.json")
    if next_poll is not None:
        snapshot = tmp_path / "next-poll.json"
        snapshot.write_text(json.dumps(next_poll), encoding="utf-8")
        env["GH_NEXT_POLL"] = str(snapshot)
    shell = _gate_shell()
    proc = subprocess.run(
        ["bash", "-c", shell],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if next_poll is not None:
        assert not snapshot.exists(), "remote_gate_wait returned before its next poll"
    reruns = int(state.read_text(encoding="utf-8")) if state.exists() else 0
    return proc, reruns


_GH_RACE_STUB = """\
#!/usr/bin/env python3
import json
import os
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
state_dir = Path(os.environ["GH_RACE_STATE"])
sha = os.environ["HEAD_SHA"]
mode = os.environ.get("RACE_MODE", "race")
cancelled_event = os.environ.get("RACE_CANCELLED", "push")
delayed = os.environ.get("RACE_DELAYED") == "1"
live_status = os.environ.get("RACE_LIVE_STATUS", "in_progress")
static_rows_text = os.environ.get("RACE_STATIC_ROWS")
static_rows = json.loads(static_rows_text) if static_rows_text else None
ids = {"push": "201", "workflow_dispatch": "202"}
cancelled_id = ids[cancelled_event]
live_event = "workflow_dispatch" if cancelled_event == "push" else "push"
live_id = ids[live_event]
static_by_id = {
    str(item["databaseId"]): item for item in static_rows or []
}
fail_list_calls = {
    int(part)
    for part in os.environ.get("RACE_FAIL_LISTS", "").split(",")
    if part
}


def count(name):
    path = state_dir / name
    return int(path.read_text(encoding="utf-8")) if path.exists() else 0


def bump(name):
    value = count(name) + 1
    (state_dir / name).write_text(str(value), encoding="utf-8")
    return value


def row(run_id, event, status, conclusion=None, created=None):
    if created is None:
        created = "2026-12-12T00:00:00Z"
        if event == "workflow_dispatch":
            created = "2026-12-12T00:00:01Z"
    return {
        "databaseId": int(run_id),
        "headSha": sha,
        "status": status,
        "conclusion": conclusion,
        "event": event,
        "createdAt": created,
    }


def visible_rows(list_call):
    if static_rows is not None:
        return [dict(item) for item in static_rows]
    if mode == "late_push":
        appear = int(os.environ.get("RACE_PUSH_APPEAR_LIST", "33"))
        if list_call >= appear:
            return [row(ids["push"], "push", "queued")]
        return []
    if count("dispatches") == 0:
        return []
    cancelled = row(
        cancelled_id, cancelled_event, "completed", conclusion="cancelled"
    )
    live = row(live_id, live_event, live_status)
    if delayed and not (state_dir / "viewed-cancelled").exists():
        return [cancelled]
    return [cancelled, live]


def view(run_id, status, conclusion):
    return {
        "status": status,
        "conclusion": conclusion,
        "jobs": [
            {
                "name": "lint",
                "status": "completed",
                "conclusion": conclusion,
            }
        ],
    }


if args[:2] == ["run", "list"]:
    list_call = bump("lists")
    if list_call in fail_list_calls:
        print("simulated gh run list failure", file=sys.stderr)
        raise SystemExit(1)
    rows = [r for r in visible_rows(list_call) if r["headSha"] == sha]
    fields = []
    if "--json" in args:
        fields = args[args.index("--json") + 1].split(",")
    if fields:
        projected = [
            {field: item.get(field) for field in fields} for item in rows
        ]
        if "--jq" in args:
            expression = args[args.index("--jq") + 1]
            proc = subprocess.run(
                ["jq", "-r", expression],
                input=json.dumps(projected),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            sys.stdout.write(proc.stdout)
            sys.stderr.write(proc.stderr)
            raise SystemExit(proc.returncode)
        print(json.dumps(projected))
    else:
        for item in rows:
            print(item["databaseId"])
elif args[:2] == ["workflow", "run"]:
    bump("dispatches")
    marker = state_dir / "lists_at_first_dispatch"
    if not marker.exists():
        marker.write_text(str(count("lists")), encoding="utf-8")
elif args[:2] == ["run", "rerun"]:
    bump("reruns")
    with (state_dir / "rerun-ids").open("a", encoding="utf-8") as fh:
        fh.write(args[2] + "\\n")
elif args[:2] == ["run", "view"]:
    run_id = args[2]
    field = args[args.index("--json") + 1] if "--json" in args else ""
    if field == "url":
        print(f"https://example.invalid/run/{run_id}")
    elif field == "jobs":
        pass
    elif run_id in static_by_id:
        item = static_by_id[run_id]
        print(json.dumps(view(run_id, item.get("status"), item.get("conclusion"))))
    elif mode == "late_push" and run_id == ids["push"]:
        print(json.dumps(view(run_id, "completed", "success")))
    elif run_id == cancelled_id:
        if field == "status,conclusion,jobs":
            (state_dir / "viewed-cancelled").write_text("1", encoding="utf-8")
        print(json.dumps(view(run_id, "completed", "cancelled")))
    elif run_id == live_id:
        print(json.dumps(view(run_id, "completed", "success")))
    else:
        raise SystemExit(f"unexpected run view id: {run_id}")
else:
    raise SystemExit(f"unexpected gh args: {args!r}")
"""


def _count_file(state_dir: Path, name: str) -> int:
    path = state_dir / name
    return int(path.read_text(encoding="utf-8")) if path.exists() else 0


def _race_gate(
    tmp_path: Path,
    *,
    cancelled: str = "push",
    delayed: bool = False,
    mode: str = "race",
    live_status: str = "in_progress",
    static_rows: list[dict] | None = None,
    fail_lists: str = "",
) -> tuple[subprocess.CompletedProcess[str], dict[str, int]]:
    repo = _repo(tmp_path)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()
    bin_dir = tmp_path / "race-bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(_GH_RACE_STUB, encoding="utf-8")
    gh.chmod(0o755)
    state_dir = tmp_path / "race-state"
    state_dir.mkdir()
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GH_RACE_STATE": str(state_dir),
        "HEAD_SHA": sha,
        "RACE_CANCELLED": cancelled,
        "RACE_MODE": mode,
        "RACE_LIVE_STATUS": live_status,
        "PRECIS_REMOTE_CI_TIMEOUT_MIN": "60",
    }
    if static_rows is not None:
        env["RACE_STATIC_ROWS"] = json.dumps(
            [{**row, "headSha": sha} for row in static_rows]
        )
    if delayed:
        env["RACE_DELAYED"] = "1"
    if fail_lists:
        env["RACE_FAIL_LISTS"] = fail_lists
    proc = subprocess.run(
        ["bash", "-c", _gate_shell()],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    counts = {
        name: _count_file(state_dir, name)
        for name in ("dispatches", "reruns", "lists", "lists_at_first_dispatch")
    }
    return proc, counts


def test_run_picker_does_not_split_several_fields_on_tab_whitespace() -> None:
    """A multi-variable tab read drops empty middle fields on bash's IFS rules."""
    assert "IFS=$'\\t' read" not in _remote_gate_function()


def test_run_listing_is_scoped_to_the_head_sha() -> None:
    """The ci/<branch> ref is reusable; only this sha's few runs are relevant."""
    body = _remote_gate_function()
    assert '--commit "${sha}"' in body
    assert "--limit 20" in body


@pytest.mark.parametrize(
    "status", ["waiting", "pending", "requested", "future_unknown"]
)
def test_every_non_completed_run_status_is_live(tmp_path: Path, status: str) -> None:
    """GitHub has more live states than queued/in_progress; anything but
    completed must outrank a cancelled run."""
    proc, counts = _race_gate(tmp_path, live_status=status)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert counts["reruns"] == 0
    assert f"following run 202 ({status})" in proc.stdout
    assert "remote gate GREEN" in proc.stdout


@pytest.mark.parametrize(
    ("conclusion", "expected_rc", "verdict"),
    [("success", 0, "remote gate GREEN"), ("failure", 1, "remote gate RED")],
)
def test_an_older_completed_verdict_beats_a_newer_cancelled_run(
    tmp_path: Path, conclusion: str, expected_rc: int, verdict: str
) -> None:
    """A completed green/red verdict is evidence; a newer cancelled run is not."""
    rows = [
        {
            "databaseId": 202,
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "cancelled",
            "createdAt": "2026-12-12T00:00:01Z",
        },
        {
            "databaseId": 201,
            "event": "push",
            "status": "completed",
            "conclusion": conclusion,
            "createdAt": "2026-12-12T00:00:00Z",
        },
    ]
    proc, counts = _race_gate(tmp_path, static_rows=rows)
    output = proc.stdout + proc.stderr
    assert proc.returncode == expected_rc, output
    assert counts["reruns"] == 0
    assert "following run 201 (completed)" in proc.stdout
    assert verdict in output


def test_same_second_completed_runs_break_ties_by_database_id(
    tmp_path: Path,
) -> None:
    """GitHub timestamps have one-second granularity; the higher id is newer."""
    rows = [
        {
            "databaseId": 202,
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "success",
            "createdAt": "2026-12-12T00:00:00Z",
        },
        {
            "databaseId": 201,
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "createdAt": "2026-12-12T00:00:00Z",
        },
    ]
    proc, _ = _race_gate(tmp_path, static_rows=rows)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "following run 202 (completed)" in proc.stdout


@pytest.mark.parametrize(
    ("cancelled", "cancelled_id", "live_id"),
    [("push", "201", "202"), ("workflow_dispatch", "202", "201")],
)
def test_the_dispatch_race_follows_the_live_run_not_the_cancelled_one(
    tmp_path: Path, cancelled: str, cancelled_id: str, live_id: str
) -> None:
    """Both push and dispatch runs appear together; the live half is the gate."""
    proc, counts = _race_gate(tmp_path, cancelled=cancelled)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert counts["dispatches"] == 1
    assert counts["reruns"] == 0
    assert f"following run {live_id} (in_progress)" in proc.stdout
    assert f"run {cancelled_id} was cancelled" not in proc.stdout
    assert "remote gate GREEN" in proc.stdout


@pytest.mark.parametrize(
    ("cancelled", "cancelled_id", "live_id"),
    [("push", "201", "202"), ("workflow_dispatch", "202", "201")],
)
def test_a_cancelled_run_is_superseded_by_a_live_run_without_a_recovery(
    tmp_path: Path, cancelled: str, cancelled_id: str, live_id: str
) -> None:
    """A cancelled first pick is re-listed before any rerun; the live run wins."""
    proc, counts = _race_gate(tmp_path, cancelled=cancelled, delayed=True)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert counts["dispatches"] == 1
    assert counts["reruns"] == 0
    assert (
        f"following run {live_id} (in_progress); run {cancelled_id} "
        "was cancelled by the ci/** group"
    ) in proc.stdout
    assert "remote gate GREEN" in proc.stdout


def test_a_push_run_at_the_dispatch_deadline_is_not_duplicated(tmp_path: Path) -> None:
    """The 10-minute fallback re-lists first: a late push run forbids dispatch."""
    proc, counts = _race_gate(tmp_path, mode="late_push")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert counts["dispatches"] == 0
    assert counts["reruns"] == 0
    assert "following run 201 (queued)" in proc.stdout
    assert "remote gate GREEN" in proc.stdout


def test_a_list_failure_at_the_dispatch_deadline_is_not_confirmed_absence(
    tmp_path: Path,
) -> None:
    """A transient gh error is not an empty run list; dispatch waits for proof."""
    proc, counts = _race_gate(tmp_path, fail_lists="33")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert counts["dispatches"] == 1
    assert counts["lists_at_first_dispatch"] > 33
    assert "not dispatching blind" in proc.stdout
    assert "remote gate GREEN" in proc.stdout


def test_cancelled_run_is_rerun_for_the_same_sha(tmp_path: Path) -> None:
    cancelled = _run_view(
        "completed", "cancelled", [_job("lint", conclusion="cancelled")]
    )
    green = _run_view("completed", "success", [_job("plan"), _job("lint")])
    proc, reruns = _gate(tmp_path, cancelled, after=green)
    assert proc.returncode == 0, proc.stderr
    assert reruns == 1
    assert "remote gate GREEN" in proc.stdout
    assert "remote gate RED" not in proc.stderr


def test_failed_gate_is_not_retried(tmp_path: Path) -> None:
    red = _run_view(
        "completed",
        "failure",
        [
            _job("plan"),
            _job("lint"),
            _job("test-linux (3.13, 5)", conclusion="failure"),
        ],
    )
    proc, reruns = _gate(tmp_path, red)
    assert proc.returncode != 0
    assert "remote gate RED" in proc.stderr
    assert "test-linux (3.13, 5): failure" in proc.stderr
    assert "scripts/ci-failed 123" in proc.stderr
    assert reruns == 0


def test_repeated_cancellation_has_a_bounded_retry_count(tmp_path: Path) -> None:
    cancelled = _run_view(
        "completed", "cancelled", [_job("lint", conclusion="cancelled")]
    )
    proc, reruns = _gate(tmp_path, cancelled, after=cancelled)
    assert proc.returncode != 0
    assert reruns == 2
    assert "stayed cancelled after 2 rerun attempts" in proc.stderr


def test_deciding_set_green_while_a_soak_leg_still_runs(tmp_path: Path) -> None:
    """gr581652 through the caller: the old whole-run status,conclusion
    poll would have kept waiting on this in_progress run; the deciding
    set's settled green is the gate's answer."""
    run = _run_view(
        "in_progress",
        None,
        [
            _job("plan"),
            _job("lint"),
            _job("gate-fast (3.13, 1)"),
            _job("gate-fast (3.13, 2)"),
            _job("soak (3.13, 1)", "in_progress", None),
        ],
    )
    before = _run_view("in_progress", None, [_job("plan"), _job("lint")])
    proc, _ = _gate(tmp_path, before, next_poll=run)
    assert proc.returncode == 0, proc.stderr
    assert "remote gate GREEN" in proc.stdout


def test_a_red_soak_leg_does_not_hold_the_gate(tmp_path: Path) -> None:
    """A failed continue-on-error leg is recorded, never gated on."""
    run = _run_view(
        "in_progress",
        None,
        [
            _job("plan"),
            _job("lint"),
            _job("gate-fast (3.13, 1)"),
            _job("gate-fast (3.13, 2)"),
            _job("soak (3.13, 1)", conclusion="failure"),
        ],
    )
    before = _run_view("in_progress", None, run["jobs"][:-1])
    proc, _ = _gate(tmp_path, before, next_poll=run)
    assert proc.returncode == 0, proc.stderr
    assert "remote gate GREEN" in proc.stdout


def test_plan_and_lint_cannot_land_before_a_late_docs_failure(tmp_path: Path) -> None:
    jobs = [_job("plan"), _job("lint"), _job("failed-first", conclusion="skipped")]
    before = _run_view("in_progress", None, jobs)
    failed = _run_view(
        "completed", "failure", [*jobs, _job("test-docs (1)", conclusion="failure")]
    )
    proc, reruns = _gate(tmp_path, before, next_poll=failed)
    assert proc.returncode != 0
    assert "remote gate GREEN" not in proc.stdout
    assert "remote gate RED" in proc.stderr
    assert "test-docs (1): failure" in proc.stderr
    assert reruns == 0


def test_a_red_deciding_job_fails_the_gate_before_completion(
    tmp_path: Path,
) -> None:
    """A red deciding job is the verdict while other jobs still run — the
    gate does not wait out the rest of the matrix."""
    run = _run_view(
        "in_progress",
        None,
        [
            _job("plan"),
            _job("lint", "in_progress", None),
            _job("test-linux (3.13, 5)", conclusion="failure"),
            _job("soak", "in_progress", None),
        ],
    )
    proc, _ = _gate(tmp_path, run)
    assert proc.returncode != 0
    assert "remote gate RED" in proc.stderr
    assert "test-linux (3.13, 5): failure" in proc.stderr
