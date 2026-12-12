"""Dark release pass (td543733): the ``release_cut`` / ``ci_verdict_poll`` /
``release_deploy`` / ``release_confirm`` job types, the cut's facts flowing
through the plan root (``precis.plans.release``), the approval guard on the
deploy, and the plan tick driving a ``release-pass`` plan. Subprocess and
HTTP are faked."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from precis import settings as psettings
from precis.plans import gates
from precis.plans import pr_class as P
from precis.plans import red_waiver as _waiver
from precis.plans import release as R
from precis.plans import templates as T
from precis.store import Store
from precis.store.types import ChunkInsert, Tag
from precis.utils import dispatch_score as _dscore
from precis.workers import factory_git as _fg
from precis.workers.job_types import ci_red_digest as crd
from precis.workers.job_types import ci_verdict_poll as cvp
from precis.workers.job_types import get_job_type, known_job_types
from precis.workers.job_types import plan_dispatch as pd
from precis.workers.job_types import release_confirm as rcf
from precis.workers.job_types import release_cut as rc
from precis.workers.job_types import release_deploy as rd
from precis.workers.job_types import release_poll as rpoll
from precis.workers.job_types import run_slice as rs
from tests._lane_rows import use_lanes

pytestmark = pytest.mark.db

SHA = "c0ffee" + "1" * 34
PREV = "9" * 12
RNG = f"{PREV}..{SHA[:12]}"


#: The fake ``origin/prod..origin/main`` range the engine-review gate
#: reads (gr597625): tests put ``release_poll._GitLand`` commits here.
_GIT_LANDS: list[Any] = []

#: The fake release scope — the cut's range plus the commits on
#: ``release/r<N>`` after it — the deploy's review hold reads (release
#: train T4): tests put ``release_poll._GitLand`` commits here.
_REL_LANDS: list[Any] = []

#: The real release-scope scan, kept before the fixture fakes it.
_REAL_RELEASE_LANDS = getattr(rc._rp, "_release_lands", None)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PRECIS_FACTORY", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(_fg, "factory_git_token", lambda: None)
    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: SHA)
    monkeypatch.delenv("PRECIS_NODE", raising=False)
    monkeypatch.delenv("PRECIS_RELEASE_HEALTH_URL", raising=False)
    # The first cut is pinned to release.cut_host and held without one
    # (gr713351); the hold and the pin are pinned in test_plan_dispatch.
    monkeypatch.setattr(R, "cut_host", lambda store: "node-a")
    # Pin deploy's backup-window clock outside the default 00:30-04:30Z
    # window (gr8888661); tests of the window override rd._utcnow directly.
    monkeypatch.setattr(
        rd, "_utcnow", lambda: datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
    )
    psettings.invalidate()
    # These op tests exercise approval, pins and rollout bookkeeping;
    # shared ancestry and exact-head CI refusal cases live in test_release_gate.
    monkeypatch.setattr(rc._rp, "_in_flight", lambda *a, **kw: None)
    monkeypatch.setattr(R, "_newest_sha_verdict", lambda *a: {"verdict": "green"})
    original_get = P._get_json

    def get(url: str, params: dict[str, Any]) -> Any:
        if url.endswith("/compare/prod...main"):
            return {"status": "ahead", "ahead_by": 1, "behind_by": 0}
        return original_get(url, params)

    monkeypatch.setattr(P, "_get_json", get)
    _GIT_LANDS.clear()
    _REL_LANDS.clear()
    monkeypatch.setattr(rc._rp, "_git_lands", lambda: (list(_GIT_LANDS), "5" * 40))
    monkeypatch.setattr(
        rc._rp, "_release_lands", lambda rel: list(_REL_LANDS), raising=False
    )


class Ctx:
    """The DispatchContext surface the ops use."""

    def __init__(
        self, store: Store, params: dict[str, Any], *, defer: Any = None
    ) -> None:
        self.store = store
        self.ref_id = 4242
        self.meta: dict[str, Any] = {"params": params}
        self.chunks: list[tuple[str, str]] = []
        self.failures: list[str] = []
        self.status: str | None = None
        self.stamped: dict[str, Any] = {}
        self.defer = defer

    def append_chunk(self, kind: str, text: str) -> None:
        self.chunks.append((kind, text))

    def set_meta(self, **kw: Any) -> None:
        self.stamped.update(kw)

    def record_failure(self, msg: str, **_kw: Any) -> None:
        self.failures.append(msg)

    def set_status(self, value: str) -> None:
        self.status = value


def _meta(store: Store, ref_id: int) -> dict[str, Any]:
    ref = store.get_ref(kind="todo", id=ref_id)
    assert ref is not None
    return dict(ref.meta or {})


def _status(store: Store, ref_id: int) -> str | None:
    for t in store.tags_for(ref_id):
        if t.prefix == "STATUS":
            return str(t.value)
    return None


def _comment(store: Store, todo_id: int, text: str) -> None:
    existing = list(store.chunks.list_chunks_for_ref(todo_id))
    ord_ = max((int(c.ord) for c in existing), default=0) + 1
    store.chunks.insert_chunks(
        todo_id,
        [ChunkInsert(ord=ord_, text=text, meta={"chunk_kind": "todo_comment"})],
    )


def _jobs_under(store: Store, todo_id: int) -> list[tuple[int, dict[str, Any]]]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, meta FROM refs WHERE kind = 'job' AND parent_id = %s "
            "AND retired_at IS NULL ORDER BY ref_id",
            (todo_id,),
        ).fetchall()
    return [(int(r[0]), dict(r[1])) for r in rows]


def _succeed(store: Store, job_id: int) -> None:
    store.add_tag(
        job_id, Tag.closed("STATUS", "succeeded"), set_by="system", replace_prefix=True
    )


def _cut(
    store: Store, *, host: str | None = None, checkout: str | None = None
) -> T.PlanMint:
    mint = T.mint_release_pass(store)
    R.record_cut(
        store,
        mint.ids["cut"],
        "r7",
        SHA,
        RNG,
        repo="o/r",
        host=host,
        checkout=checkout,
    )
    return mint


# ── registry ──────────────────────────────────────────────────────


def test_registry_and_executors() -> None:
    for name, executor in (
        ("release_cut", "ssh_node"),
        ("ci_verdict_poll", "job_inproc"),
        ("release_deploy", "ssh_node"),
        ("release_confirm", "ssh_node"),
        ("release_poll", "job_inproc"),
    ):
        spec = get_job_type(name)
        assert spec is not None, name
        assert spec.compatible_executors == frozenset({executor})
        assert name in known_job_types()
    for name in ("release_cut", "release_deploy", "release_confirm"):
        spec = get_job_type(name)
        assert spec is not None and spec.submit is not None and spec.poll is not None
    for name in ("ci_verdict_poll", "release_poll"):
        poll = get_job_type(name)
        assert poll is not None and poll.dispatch is not None and poll.dedupe_pending


# ── the cut flows through the plan root ─────────────────────────────


def test_record_cut_stamps_root_gate_loop_and_ask(store: Store) -> None:
    mint = _cut(store)
    rel = _meta(store, mint.root_id)["release"]
    assert (rel["rN"], rel["sha"], rel["range"], rel["repo"]) == ("r7", SHA, RNG, "o/r")
    assert rel["cut_at"].endswith("Z")
    want = {"kind": "tests-green", "args": {"range": RNG}}
    assert _meta(store, mint.ids["gate"])["gate"] == want
    assert _meta(store, mint.ids["loop"])["loop"]["until"] == want
    ask = _meta(store, mint.ids["approval"])["ask"]
    assert ask["options"] == ["deploy r7", "hold"]
    assert ask["blocks"] == f"td{mint.ids['deploy']}"
    assert R.release_of(store, mint.ids["deploy"]) == rel
    # Closed until a verdict exists; a green row opens it.
    assert not gates.evaluate(store, want, todo_id=mint.ids["gate"]).open
    assert R.record_ci_verdict(store, SHA, RNG, "green", "55") == (
        f"ci verdict recorded: {SHA[:9]} green"
    )
    assert gates.evaluate(store, want, todo_id=mint.ids["gate"]).open


def test_pending_gate_stays_closed_before_the_cut(store: Store) -> None:
    mint = T.mint_release_pass(store)
    spec = _meta(store, mint.ids["gate"])["gate"]
    assert not gates.evaluate(store, spec, todo_id=mint.ids["gate"]).open
    assert R.release_of(store, mint.ids["deploy"]) is None


def test_store_verdict_rows_match_the_script_shape(store: Store) -> None:
    R.record_ci_verdict(store, SHA, RNG, "red", "1")
    R.record_ci_verdict(store, SHA, RNG, "green", "2")
    rows = gates.read_ci_verdicts(store)
    assert [(r["sha"], r["verdict"], r["run_id"]) for r in rows] == [
        (SHA[:12], "green", "2")
    ]
    assert R.record_ci_verdict(store, SHA, RNG, "maybe").endswith("not green|red")


def test_a_red_never_overwrites_a_waived_row_but_a_green_does() -> None:
    """Store twin of the scripts/release waiver rule (td626990): the
    waiver row is a standing decision on ONE run — a red poll from the
    same run (a poll that could not read the waiver, a retried poll)
    leaves it; a red from another run on the head, or a fresh green,
    replaces it; other shas and plain rows behave as before."""
    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    waived = {
        "sha": SHA[:12],
        "range": RNG,
        "verdict": "green",
        "run_id": "31",
        "at": "2026-11-10T11:00:00Z",
        "waived": {
            "gripe": 77,
            "tests": ["tests/t.py::a"],
            "run_id": "31",
            "attempt": 1,
        },
    }
    other = {"sha": "1" * 12, "verdict": "red", "run_id": "1", "at": "x"}
    prev: list[dict[str, Any]] = [other, waived]
    assert R.ci_verdict_rows(SHA, RNG, "red", "31", prev, now) == prev
    # a red from a different run is that run's own verdict
    rows = R.ci_verdict_rows(SHA, RNG, "red", "99", prev, now)
    assert [(r["verdict"], r["run_id"]) for r in rows] == [("red", "1"), ("red", "99")]
    rows = R.ci_verdict_rows(SHA, RNG, "green", "99", prev, now)
    assert [r["verdict"] for r in rows] == ["red", "green"]
    assert "waived" not in rows[-1] and rows[-1]["run_id"] == "99"
    # a red on a different sha, or over a plain row, records as ever
    rows = R.ci_verdict_rows("2" * 40, RNG, "red", "5", prev, now)
    assert rows[:2] == prev and rows[-1]["sha"] == "2" * 12
    plain = {**waived}
    del plain["waived"]
    rows = R.ci_verdict_rows(SHA, RNG, "red", "99", [plain], now)
    assert [(r["verdict"], r["run_id"]) for r in rows] == [("red", "99")]


def test_record_ci_verdict_red_keeps_the_waived_row_and_the_gate_open(
    store: Store,
) -> None:
    """Through the writer itself (the ci_verdict_poll path): a red from a
    waived run records nothing, so ``tests-green`` keeps reading the
    standing green-waived row."""
    psettings.set_setting(
        gates.CI_VERDICTS_KEY,
        json.dumps(
            [
                {
                    "sha": SHA[:12],
                    "range": RNG,
                    "verdict": "green",
                    "run_id": "31",
                    "at": "2026-11-10T11:00:00Z",
                    "waived": {
                        "gripe": 77,
                        "tests": ["tests/t.py::a"],
                        "run_id": "31",
                        "attempt": 1,
                    },
                }
            ]
        ),
        store=store,
    )
    line = R.record_ci_verdict(store, SHA, RNG, "red", "31")
    assert line == f"ci verdict recorded: {SHA[:9]} red"
    rows = gates.read_ci_verdicts(store)
    assert len(rows) == 1 and rows[0]["verdict"] == "green"
    assert rows[0]["waived"]["gripe"] == 77 and rows[0]["waived"]["run_id"] == "31"
    # a red from a different run replaces the waiver: that run's own verdict
    R.record_ci_verdict(store, SHA, RNG, "red", "99")
    rows = gates.read_ci_verdicts(store)
    assert len(rows) == 1 and rows[0]["verdict"] == "red"
    assert "waived" not in rows[0]


def test_store_prod_head_merges_landed(store: Store) -> None:
    R.record_prod_head(store, "a" * 40, ["b" * 12])
    R.record_prod_head(store, "d" * 40, ["e" * 12])
    rec = gates.read_prod_head(store)
    assert rec is not None and rec["head"] == "d" * 40
    assert rec["landed"] == ["e" * 12, "a" * 12, "b" * 12]


# ── the approval guard ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("answer", "ok"),
    [
        (None, False),
        ("answer: hold", False),
        ("answer: deploy r6", False),
        ("answer: deploy r7", True),
        ("Answer: Deploy r7 — looks fine", True),
    ],
)
def test_deploy_needs_a_deploy_answer_for_the_cut(
    store: Store, answer: str | None, ok: bool
) -> None:
    mint = _cut(store)
    if answer is not None:
        _comment(store, mint.ids["approval"], answer)
    rn, why = R.approval(store, mint.ids["deploy"])
    assert (rn == "r7") is ok, why
    refusal = rd.validate_submit(store, params={"todo_id": mint.ids["deploy"]})
    assert (refusal is None) is ok, refusal


def test_deploy_refused_before_the_cut_and_with_the_factory_off(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    mint = T.mint_release_pass(store)
    refusal = rd.validate_submit(store, params={"todo_id": mint.ids["deploy"]})
    assert refusal is not None and "no cut recorded" in refusal
    R.record_cut(store, mint.ids["cut"], "r7", SHA, RNG)
    _comment(store, mint.ids["approval"], "answer: deploy r7")
    monkeypatch.setenv("PRECIS_FACTORY", "off")
    refusal = rd.validate_submit(store, params={"todo_id": mint.ids["deploy"]})
    assert refusal is not None and "factory is off" in refusal
    assert rc.validate_submit(store, params={}) is not None


@pytest.mark.parametrize(
    ("clock", "held"),
    [
        ((3, 30), True),  # inside the default 00:30-04:30Z backup window
        ((4, 30), False),  # the window is half-open: its end is outside
        ((12, 0), False),
    ],
)
def test_deploy_dispatch_holds_inside_the_backup_window(
    store: Store, monkeypatch: pytest.MonkeyPatch, clock: tuple[int, int], held: bool
) -> None:
    """gr697664: inside the window the dispatch-time refusal holds the job
    (the tick mints nothing); outside it the same approved node launches."""
    mint = _cut(store)
    _comment(store, mint.ids["approval"], "answer: deploy r7")
    monkeypatch.setattr(
        rd, "_utcnow", lambda: datetime(2026, 11, 16, *clock, tzinfo=UTC)
    )
    refusal = rd.validate_submit(store, params={"todo_id": mint.ids["deploy"]})
    if held:
        assert refusal is not None and "00:30-04:30Z" in refusal, refusal
    else:
        assert refusal is None, refusal


def test_deploy_hold_follows_the_window_setting(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    mint = _cut(store)
    _comment(store, mint.ids["approval"], "answer: deploy r7")
    monkeypatch.setattr(
        rd, "_utcnow", lambda: datetime(2026, 11, 16, 22, 0, tzinfo=UTC)
    )
    params = {"todo_id": mint.ids["deploy"]}
    assert rd.validate_submit(store, params=params) is None
    psettings.set_setting("release.no_release_windows", "21:30-23:30", store=store)
    refusal = rd.validate_submit(store, params=params)
    assert refusal is not None and "21:30-23:30Z" in refusal
    # An unparsable value holds nothing here: the script's guard decides.
    psettings.set_setting("release.no_release_windows", "garbage", store=store)
    assert rd.validate_submit(store, params=params) is None


def test_deploy_node_without_an_approval_ask_is_refused(store: Store) -> None:
    mint = _cut(store)
    with store.pool.connection() as conn:
        conn.execute(
            "DELETE FROM links WHERE src_ref_id = %s AND relation = 'blocked-by'",
            (mint.ids["deploy"],),
        )
    rn, why = R.approval(store, mint.ids["deploy"])
    assert rn is None and "no approval ask" in why


# ── ci_verdict_poll ─────────────────────────────────────────────────


def _run(rid: int, status: str, conclusion: str | None, **kw: Any) -> dict[str, Any]:
    return {
        "id": rid,
        "path": ".github/workflows/check.yml",
        "head_sha": SHA,
        "head_branch": "release/r7",
        "status": status,
        "conclusion": conclusion,
        **kw,
    }


def test_verdict_of_picks_the_newest_check_run_on_the_release_branch() -> None:
    runs = [
        _run(1, "completed", "failure"),
        _run(3, "completed", "success"),
        _run(9, "completed", "failure", head_branch="main"),
        _run(8, "completed", "failure", path=".github/workflows/other.yml"),
    ]
    assert cvp.verdict_of(runs, SHA, "release/r7")[:2] == ("green", "3")
    assert cvp.verdict_of(runs, SHA)[:2] == ("red", "9")
    assert cvp.verdict_of([_run(4, "in_progress", None)], SHA, "release/r7")[0] == (
        "pending"
    )
    # gr752626: cancelled is no verdict — only failure is red.
    assert cvp.verdict_of([_run(5, "completed", "cancelled")], SHA, "release/r7")[
        0
    ] == ("cancelled")
    assert cvp.verdict_of([_run(6, "completed", "timed_out")], SHA, "release/r7")[
        0
    ] == ("cancelled")
    assert cvp.verdict_of([], SHA, "release/r7")[0] == "pending"


def _fake_github(
    monkeypatch: pytest.MonkeyPatch,
    runs: list[dict[str, Any]] | None,
    status: int = 200,
) -> list[tuple[str, dict[str, Any], dict[str, str]]]:
    calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def get(url: str, params: dict[str, Any], headers: dict[str, str]) -> Any:
        calls.append((url, params, headers))
        if runs is None:
            raise OSError("network down")
        if url.endswith("/jobs"):
            # A readable, soakless listing: the run's own conclusion stands.
            return SimpleNamespace(
                status_code=status, json=lambda: {"total_count": 0, "jobs": []}
            )
        return SimpleNamespace(status_code=status, json=lambda: {"workflow_runs": runs})

    monkeypatch.setattr(cvp, "_http_get", get)
    return calls


def test_poll_records_green_from_the_plan_root(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    mint = _cut(store)
    monkeypatch.setenv("GH_TOKEN", "tok")
    calls = _fake_github(monkeypatch, [_run(31, "completed", "success")])
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    url, params, headers = calls[0]
    assert url == "https://api.github.com/repos/o/r/actions/runs"
    assert params["head_sha"] == SHA
    assert headers["Authorization"] == "Bearer tok"
    assert ctx.stamped["ci_verdict_poll"]["state"] == "green"
    row = gates.read_ci_verdicts(store)[-1]
    assert (row["sha"], row["range"], row["verdict"], row["run_id"]) == (
        SHA[:12],
        RNG,
        "green",
        "31",
    )
    spec = _meta(store, mint.ids["gate"])["gate"]
    assert gates.evaluate(store, spec, todo_id=mint.ids["gate"]).open


def test_poll_records_red(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    mint = _cut(store)
    _fake_github(monkeypatch, [_run(32, "completed", "failure")])
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    cvp._dispatch(ctx, cvp.SPEC)
    assert gates.read_ci_verdicts(store)[-1]["verdict"] == "red"
    spec = _meta(store, mint.ids["gate"])["gate"]
    verdict = gates.evaluate(store, spec, todo_id=mint.ids["gate"])
    assert not verdict.open and "CI red" in verdict.why


def _job(
    name: str, status: str = "completed", conclusion: str | None = "success"
) -> dict[str, Any]:
    return {"name": name, "status": status, "conclusion": conclusion}


def _gate_jobs(
    soak: tuple[str, str | None] | None = ("in_progress", None),
    **over: tuple[str, str | None] | None,
) -> list[dict[str, Any]]:
    """The jobs of a gate-shaped check.yml run: plan, lint, three
    gate-fast legs, then the soak legs and ``verdict-soak`` in the
    ``soak`` state (``None``: the matrix has not expanded — no soak job
    at all). ``over`` replaces the ``(status, conclusion)`` of ``lint``,
    ``plan``, ``leg1`` or ``leg2`` (the first or second gate-fast leg);
    ``None`` drops it."""
    jobs: dict[str, tuple[str, str | None]] = {
        "plan": ("completed", "success"),
        "lint": ("completed", "success"),
        "failed-first": ("completed", "skipped"),
        "gate-fast (3.13, 1)": ("completed", "success"),
        "gate-fast (3.13, 2)": ("completed", "success"),
        "gate-fast (3.13, 3)": ("completed", "success"),
        "test-other": ("completed", "skipped"),
    }
    if soak is not None:
        jobs["soak (3.13, 1)"] = soak
        jobs["soak (3.13, 2)"] = soak
        jobs["verdict-soak"] = (
            ("queued", None) if soak[0] != "completed" else ("completed", soak[1])
        )
    keys = {
        "lint": "lint",
        "plan": "plan",
        "leg1": "gate-fast (3.13, 1)",
        "leg2": "gate-fast (3.13, 2)",
    }
    for key, value in over.items():
        if value is None:
            del jobs[keys[key]]
        else:
            jobs[keys[key]] = value
    return [_job(name, *state) for name, state in jobs.items()]


@pytest.mark.parametrize(
    ("jobs", "green"),
    [
        (_gate_jobs(), True),
        (_gate_jobs(soak=("queued", None)), True),
        (_gate_jobs(soak=("completed", "failure")), True),
        (_gate_jobs(soak=("completed", "success")), True),
        (_gate_jobs(soak=None), False),
        (_gate_jobs(soak=("completed", "skipped")), False),
        (_gate_jobs(leg2=("in_progress", None)), False),
        (_gate_jobs(leg2=("completed", "failure")), False),
        (_gate_jobs(leg2=("completed", "skipped")), False),
        (_gate_jobs(leg2=None), False),
        (_gate_jobs(lint=("in_progress", None)), False),
        (_gate_jobs(lint=("completed", "failure")), False),
        (_gate_jobs(lint=None), False),
        (_gate_jobs(plan=("completed", "failure")), False),
        ([*_gate_jobs(), _job("gate-fast (3.13, 2)")], False),
        ([*_gate_jobs(), _job("lint")], False),
        ([], False),
    ],
    ids=[
        "soak-running",
        "soak-queued",
        "soak-red",
        "soak-green",
        "no-soak-job-yet",
        "soak-skipped",
        "gate-leg-running",
        "gate-leg-red",
        "gate-leg-skipped",
        "gate-leg-missing",
        "lint-running",
        "lint-red",
        "no-lint",
        "another-job-red",
        "gate-leg-listed-twice",
        "lint-listed-twice",
        "no-jobs",
    ],
)
def test_gate_legs_green_is_lint_plus_the_whole_gate_matrix(
    jobs: list[dict[str, Any]], green: bool
) -> None:
    """Reto 2026-11-19 (me580555): the gate legs are the release verdict,
    the soak is not. A started soak leg is GitHub's word that the whole
    gate-fast matrix passed; without one — the matrix not expanded yet,
    or a FULL shape — there is no early verdict."""
    assert cvp.gate_legs_green(jobs) is green


@pytest.mark.parametrize("conclusion", ["skipped", "neutral"])
def test_soakless_run_requires_success_for_green(
    monkeypatch: pytest.MonkeyPatch, conclusion: str
) -> None:
    monkeypatch.setattr(cvp, "fetch_jobs", lambda repo, run_id: _gate_jobs(soak=None))
    run = _run(41, "completed", conclusion)
    assert cvp.gate_verdict("o/r", [run], SHA)[0] == "cancelled"


def _fake_github_jobs(
    monkeypatch: pytest.MonkeyPatch,
    runs: list[dict[str, Any]],
    jobs: list[dict[str, Any]],
    total: int | None = None,
) -> list[str]:
    """``_fake_github`` that also answers the run's jobs listing."""
    urls: list[str] = []

    def get(url: str, params: dict[str, Any], headers: dict[str, str]) -> Any:
        urls.append(url)
        if url.endswith("/jobs"):
            body: dict[str, Any] = {
                "total_count": len(jobs) if total is None else total,
                "jobs": jobs,
            }
            assert params == {"filter": "latest", "per_page": 100}
        else:
            body = {"workflow_runs": runs}
        return SimpleNamespace(status_code=200, json=lambda: body)

    monkeypatch.setattr(cvp, "_http_get", get)
    return urls


@pytest.mark.parametrize(
    ("run", "soak"),
    [
        (_run(41, "in_progress", None), ("in_progress", None)),
        (_run(41, "completed", "failure"), ("completed", "failure")),
        (_run(41, "completed", "cancelled"), ("completed", "cancelled")),
    ],
    ids=["soak-still-running", "soak-red", "soak-cancelled"],
)
def test_poll_records_green_on_the_gate_legs_whatever_the_soak_does(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    run: dict[str, Any],
    soak: tuple[str, str | None],
) -> None:
    """The deploy does not wait for the soak: lint and the gate-fast
    matrix green record the release green while the run is still going,
    and a run the soak alone turned red is not a red release."""
    mint = _cut(store)
    urls = _fake_github_jobs(monkeypatch, [run], _gate_jobs(soak=soak))
    parks: list[Any] = []
    ctx = Ctx(
        store, {"todo_id": mint.ids["poll"]}, defer=lambda at, note: parks.append(at)
    )
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and parks == []
    assert urls[-1] == "https://api.github.com/repos/o/r/actions/runs/41/jobs"
    row = gates.read_ci_verdicts(store)[-1]
    assert (row["sha"], row["verdict"], row["run_id"]) == (SHA[:12], "green", "41")
    assert "the soak does not gate" in ctx.chunks[-1][1]
    spec = _meta(store, mint.ids["gate"])["gate"]
    assert gates.evaluate(store, spec, todo_id=mint.ids["gate"]).open


@pytest.mark.parametrize(
    ("jobs", "total"),
    [
        (_gate_jobs(soak=None), None),
        (_gate_jobs(leg2=("in_progress", None)), None),
        (_gate_jobs(), 40),
    ],
    ids=["matrix-not-expanded", "gate-leg-running", "partial-listing"],
)
def test_poll_keeps_waiting_until_the_gate_legs_are_in(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    jobs: list[dict[str, Any]],
    total: int | None,
) -> None:
    mint = _cut(store)
    _fake_github_jobs(monkeypatch, [_run(42, "in_progress", None)], jobs, total)
    parks: list[Any] = []

    def defer(at: datetime, note: str) -> bool:
        parks.append(at)
        return True

    ctx = Ctx(store, {"todo_id": mint.ids["poll"]}, defer=defer)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert gates.read_ci_verdicts(store) == []


def test_poll_stays_pending_on_a_red_run_whose_jobs_are_unreadable(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that ended not-green may be red on the soak alone. With the
    jobs listing unreadable the poll records nothing — a recorded red is
    final and would start the fix loop on a green release."""
    mint = _cut(store)
    _fake_github_jobs(
        monkeypatch, [_run(44, "completed", "failure")], _gate_jobs(), total=40
    )
    parks: list[Any] = []

    def defer(at: datetime, note: str) -> bool:
        parks.append(note)
        return True

    ctx = Ctx(store, {"todo_id": mint.ids["poll"]}, defer=defer)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert "its jobs are unreadable" in parks[0]
    assert gates.read_ci_verdicts(store) == []


@pytest.mark.parametrize(
    "name", ["lint", "test-linux (3.13, 2)", "gate-fast (3.13, 2)"]
)
def test_verdict_of_red_on_failed_blocking_job_while_run_in_progress(name: str) -> None:
    runs = [_run(43, "in_progress", None)]
    assert cvp.verdict_of(runs, SHA, jobs=[_job(name, "completed", "failure")]) == (
        "red",
        "43",
        f"job {name} failed; run still in progress",
    )


@pytest.mark.parametrize(
    "jobs",
    [
        None,
        [_job("soak-extra", "completed", "failure")],
        [_job("lint", "completed", "timed_out")],
    ],
)
def test_verdict_of_stays_pending_without_a_blocking_failure(
    jobs: list[dict[str, Any]] | None,
) -> None:
    assert cvp.verdict_of([_run(43, "in_progress", None)], SHA, jobs=jobs) == (
        "pending",
        "43",
        "run 43 is in_progress",
    )


@pytest.mark.parametrize("status", ["completed", "in_progress"])
def test_poll_records_red_when_a_gate_leg_failed(
    store: Store, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    mint = _cut(store)
    sibling = (
        ("in_progress", None) if status == "in_progress" else ("completed", "success")
    )
    jobs = _gate_jobs(soak=None, leg1=sibling, leg2=("completed", "failure"))
    conclusion = "failure" if status == "completed" else None
    _fake_github_jobs(monkeypatch, [_run(43, status, conclusion)], jobs)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    cvp._dispatch(ctx, cvp.SPEC)
    assert gates.read_ci_verdicts(store)[-1]["verdict"] == "red"


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out"])
def test_poll_reports_stopped_gate_leg_as_over_budget(
    store: Store, monkeypatch: pytest.MonkeyPatch, conclusion: str
) -> None:
    mint = _cut(store)
    jobs = _gate_jobs(soak=None, leg2=("completed", conclusion))
    _fake_github_jobs(
        monkeypatch, [_run(43, "completed", "failure", run_attempt=2)], jobs
    )
    parks: list[str] = []

    def defer(at: datetime, note: str) -> bool:
        parks.append(note)
        return True

    ctx = Ctx(store, {"todo_id": mint.ids["poll"]}, defer=defer)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert gates.read_ci_verdicts(store) == []
    assert len(parks) == 1
    assert "over budget (no verdict): gate-fast (3.13, 2)" in parks[0]
    assert ctx.stamped["ci_verdict_poll"]["state"] == "cancelled"


@pytest.mark.parametrize("conclusion", ["cancelled", "failure", "success"])
def test_poll_superseded_run_adopts_head_without_a_fix_iteration(
    store: Store, monkeypatch: pytest.MonkeyPatch, conclusion: str
) -> None:
    mint = _cut(store)
    head = "a" * 40
    runs = [
        _run(31, "completed", conclusion),
        _run(32, "in_progress", None, head_sha=head),
    ]
    _fake_github(monkeypatch, runs)
    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: head)
    children = _children(store, mint.ids["loop"])
    parks: list[str] = []

    def defer(at: datetime, note: str) -> bool:
        parks.append(note)
        return True

    ctx = Ctx(
        store,
        {"todo_id": mint.ids["poll"], "sha": SHA, "range": RNG},
        defer=defer,
    )
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert ctx.stamped["ci_verdict_poll"]["state"] == "pending"
    assert f"superseded by {head[:9]}" in ctx.chunks[-1][1]
    assert len(parks) == 1
    rel = R.release_of(store, mint.ids["poll"])
    assert rel is not None and rel["sha"] == head
    assert gates.read_ci_verdicts(store) == []
    pd.run_pass(store)
    assert _children(store, mint.ids["loop"]) == children
    next_ctx = Ctx(store, ctx.stamped["params"], defer=lambda at, note: True)
    cvp._dispatch(next_ctx, cvp.SPEC)
    assert next_ctx.failures == []
    assert next_ctx.stamped["ci_verdict_poll"]["run_id"] == "32"
    assert next_ctx.stamped["ci_verdict_poll"]["state"] == "pending"
    assert gates.read_ci_verdicts(store) == []


@pytest.mark.parametrize("conclusion", ["failure", "success"])
def test_poll_unreadable_head_records_no_verdict(
    store: Store, monkeypatch: pytest.MonkeyPatch, conclusion: str
) -> None:
    mint = _cut(store)
    _fake_github(monkeypatch, [_run(31, "completed", conclusion)])
    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: None)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]}, defer=lambda at, note: True)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert ctx.stamped["ci_verdict_poll"]["state"] == "pending"
    assert gates.read_ci_verdicts(store) == []


@pytest.mark.parametrize("head", ["a" * 40, None])
def test_digest_refuses_stale_or_unreadable_release_head(
    store: Store,
    checkout: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    head: str | None,
) -> None:
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    it = T.mint_body(store, mint.ids["loop"], "release-fix", iteration=1).ids
    children = _children(store, mint.ids["loop"])
    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: head)
    ctx = Ctx(store, {"todo_id": it["digest"]})
    assert crd.submit(ctx, None) is None
    assert ("superseded" if head else "unreadable") in ctx.failures[0]
    assert checkout["argv"] == []
    assert _children(store, mint.ids["loop"]) == children


@pytest.mark.parametrize(
    "runs", [[_run(33, "in_progress", None)], [], None], ids=["running", "none", "net"]
)
def test_poll_parks_while_pending_and_records_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch, runs: Any
) -> None:
    mint = _cut(store)
    _fake_github(monkeypatch, runs)
    parks: list[tuple[datetime, str]] = []

    def defer(at: datetime, note: str) -> bool:
        parks.append((at, note))
        return True

    ctx = Ctx(store, {"todo_id": mint.ids["poll"]}, defer=defer)
    before = datetime.now(UTC)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert len(parks) == 1
    wait = parks[0][0] - before
    assert timedelta(minutes=9) < wait <= timedelta(minutes=10, seconds=5)
    assert "pending" in ctx.chunks[-1][1]
    assert gates.read_ci_verdicts(store) == []


@pytest.mark.parametrize(
    ("age_min", "expected"),
    [
        (None, cvp.POLL_INTERVAL),
        (5, cvp.POLL_INTERVAL),
        (8, cvp.POLL_INTERVAL_LATE),
        (19, cvp.POLL_INTERVAL_LATE),
        (40, cvp.POLL_INTERVAL_LATE),
    ],
)
def test_poll_interval_quickens_on_an_old_run(
    age_min: int | None, expected: timedelta
) -> None:
    """gr611302: a run 8+ min old can have its gate legs in — poll every
    2 min instead of 10 so the gate stops eating the fixed wait."""
    age = timedelta(minutes=age_min) if age_min is not None else None
    assert cvp.poll_interval(age) == expected
    assert expected <= timedelta(minutes=10)


def test_poll_parks_two_minutes_on_an_old_run(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dispatch wiring: an in_progress run created 30 min ago parks
    for POLL_INTERVAL_LATE, not the fixed ten minutes."""
    mint = _cut(store)
    created = (datetime.now(UTC) - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _fake_github(monkeypatch, [_run(35, "in_progress", None, created_at=created)])
    parks: list[tuple[datetime, str]] = []

    def defer(at: datetime, note: str) -> bool:
        parks.append((at, note))
        return True

    ctx = Ctx(store, {"todo_id": mint.ids["poll"]}, defer=defer)
    before = datetime.now(UTC)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert len(parks) == 1
    wait = parks[0][0] - before
    assert timedelta(minutes=1) < wait <= timedelta(minutes=2, seconds=5)
    assert gates.read_ci_verdicts(store) == []


def test_poll_fails_past_the_park_cap(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    mint = _cut(store)
    _fake_github(monkeypatch, [_run(34, "queued", None)])
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]}, defer=lambda at, note: False)
    cvp._dispatch(ctx, cvp.SPEC)
    assert len(ctx.failures) == 1 and "still pending" in ctx.failures[0]


def _rerun_poll_ctx(store: Store, todo_id: int, before: int = 1) -> Ctx:
    """A poll ctx as the tick mints it for a ``validated:`` rerun
    (gr588028 F4): ``rerun_of`` + the pre-rerun attempt baseline."""
    ctx = Ctx(store, {"todo_id": todo_id})
    ctx.meta["rerun_of"] = "31"
    ctx.meta["rerun_attempt_before"] = before
    return ctx


def test_a_rerun_poll_reads_a_stale_attempt_as_pending(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr588028 F4: the run id survives a rerun — a completed red
    verdict AT the pre-rerun attempt is the OLD verdict: pending
    (re-park), never recorded, and the job meta shows what it saw."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_run(31, "completed", "failure", run_attempt=1)])
    parks: list[tuple[datetime, str]] = []
    ctx = _rerun_poll_ctx(store, mint.ids["poll"], before=1)

    def _park(at: datetime, note: str) -> bool:
        parks.append((at, note))
        return True

    ctx.defer = _park
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert len(parks) == 1
    stamped = ctx.stamped["ci_verdict_poll"]
    assert stamped["state"] == "pending"
    assert stamped["run_attempt"] == 1
    assert "pre-rerun baseline" in ctx.chunks[-1][1]
    assert gates.read_ci_verdicts(store) == []


def test_a_rerun_poll_records_red_past_the_baseline(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A red verdict on a HIGHER attempt is the rerun's own — recorded
    (the tick then re-arms the digest)."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_run(31, "completed", "failure", run_attempt=2)])
    ctx = _rerun_poll_ctx(store, mint.ids["poll"], before=1)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert ctx.stamped["ci_verdict_poll"]["state"] == "red"
    assert ctx.stamped["ci_verdict_poll"]["run_attempt"] == 2
    assert gates.read_ci_verdicts(store)[-1]["verdict"] == "red"


def test_a_rerun_poll_records_green_past_the_baseline(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A green verdict on a higher attempt is fresh — recorded (the
    tick closes the fix node)."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_run(31, "completed", "success", run_attempt=2)])
    ctx = _rerun_poll_ctx(store, mint.ids["poll"], before=1)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert gates.read_ci_verdicts(store)[-1]["verdict"] == "green"


def test_an_ordinary_poll_ignores_the_attempt(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No baseline, no freshness check: a plain poll records the
    completed verdict whatever the run's attempt."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_run(36, "completed", "failure", run_attempt=1)])
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert ctx.stamped["ci_verdict_poll"]["state"] == "red"
    assert "run_attempt" not in ctx.stamped["ci_verdict_poll"]
    assert gates.read_ci_verdicts(store)[-1]["verdict"] == "red"


# ── a stopped run is no verdict (gr752626) ────────────────────────


def test_a_cancelled_run_fires_one_rerun_and_parks_pending(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr752626: a cancelled run on the current head is no verdict — the
    poll fires ``gh run rerun --failed`` once (the claim stamped before
    ``gh`` runs; only the stopped legs re-run), parks pending and
    records nothing; a second tick seeing the same attempt fires
    nothing."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_run(31, "completed", "cancelled", run_attempt=1)])
    gh = _fake_gh(monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert gh == [["run", "rerun", "31", "--failed", "--repo", "o/r"]]
    assert gates.read_ci_verdicts(store) == []
    assert ctx.stamped["ci_verdict_poll"]["state"] == "cancelled"
    marker = _meta(store, mint.ids["poll"])["ci_verdict_stall"]
    assert marker["sha"] == SHA and marker["rerun"] == "31"
    assert any("gh run rerun 31" in c for c in _poll_comments(store, mint.ids["poll"]))
    # The same cancelled attempt next tick: the re-run is still
    # landing — watch, never a second fire.
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert len(gh) == 1
    assert gates.read_ci_verdicts(store) == []


def test_a_cancelled_run_without_a_branch_fires_no_rerun(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The head check is the re-run's supersede guard (gr685062): a
    poll node under no recorded cut has no release branch, so a
    cancelled run just parks — a re-run of a run it cannot prove
    current cancels the live gate."""
    node = int(store.insert_ref(kind="todo", slug=None, title="a poll", meta=None).id)
    _fake_github(monkeypatch, [_run(31, "completed", "cancelled", run_attempt=1)])
    gh = _fake_gh(monkeypatch)
    ctx = Ctx(
        store,
        {"sha": SHA, "range": RNG, "repo": "o/r", "todo_id": node},
    )
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert gh == []
    assert gates.read_ci_verdicts(store) == []


def test_a_second_stop_files_one_hang_ask_not_a_red(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr752626: a re-run was already asked for (attempt 2+) and the run
    ended cancelled again — a hang, reported once on the plan root as a
    records-only ask; still no verdict, no second re-run, no red."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_run(31, "completed", "cancelled", run_attempt=2)])
    gh = _fake_gh(monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert gh == []
    assert gates.read_ci_verdicts(store) == []
    asks = _ruling_asks(store, mint.root_id)
    assert len(asks) == 1
    ask_id, meta = asks[0]
    assert meta["ask"]["options"] == ["acknowledged"]
    assert meta["ask"]["blocks"] == "nothing"
    assert "cancelled" in meta["ask"]["context"]
    tags = {str(t.value) for t in store.tags_for(ask_id)}
    assert {"ask-user", "showstopper", f"plan:{mint.root_id}"} <= tags
    marker = _meta(store, mint.ids["poll"])["ci_verdict_stall"]
    assert marker["sha"] == SHA and "hang_asked" in marker
    # A second tick files no second ask and still parks, never fails.
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert len(_ruling_asks(store, mint.root_id)) == 1
    assert gh == []


def test_a_rerun_then_a_cancelled_second_attempt_is_the_hang(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The poll's own re-run landing cancelled is the same second stop:
    the marker says it already fired, so attempt 2 cancelled files the
    hang ask, never another re-run."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_run(31, "completed", "cancelled", run_attempt=1)])
    gh = _fake_gh(monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert gh == [["run", "rerun", "31", "--failed", "--repo", "o/r"]]
    # GitHub flipped the run to attempt 2 and it cancelled again.
    _fake_github(monkeypatch, [_run(31, "completed", "cancelled", run_attempt=2)])
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert len(gh) == 1
    asks = _ruling_asks(store, mint.root_id)
    assert len(asks) == 1 and "cancelled" in asks[0][1]["ask"]["context"]
    assert gates.read_ci_verdicts(store) == []


def test_a_refused_rerun_is_noted_not_looped(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 403 from ``gh run rerun`` is one comment plus the marker —
    the poll keeps watching, it does not loop the re-run."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_run(31, "completed", "cancelled", run_attempt=1)])
    gh = _fake_gh(monkeypatch, rc=1, stderr="gh: Resource not accessible (HTTP 403)")
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert len(gh) == 1
    comments = _poll_comments(store, mint.ids["poll"])
    assert any("refused" in c and "403" in c for c in comments)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert len(gh) == 1


def _github_seq(
    monkeypatch: pytest.MonkeyPatch, seq: list[list[dict[str, Any]]]
) -> None:
    """``_http_get`` answering each runs-list call from ``seq`` in order
    (the last entry repeats); the jobs listing stays an empty, readable
    one."""
    calls = iter(seq)

    def get(url: str, params: dict[str, Any], headers: dict[str, str]) -> Any:
        if url.endswith("/jobs"):
            return SimpleNamespace(
                status_code=200, json=lambda: {"total_count": 0, "jobs": []}
            )
        return SimpleNamespace(
            status_code=200, json=lambda: {"workflow_runs": next(calls, seq[-1])}
        )

    monkeypatch.setattr(cvp, "_http_get", get)


def test_a_newer_run_seen_at_fire_time_holds_the_rerun(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr752626 review: the runs list the verdict read is stale at fire
    time — a last fresh read that picks a NEWER run on the same
    branch+sha holds the fire: the re-run joins the branch's
    concurrency group and would cancel the live gate (gr685062)."""
    mint = _cut(store)
    stopped = _run(31, "completed", "cancelled", run_attempt=1)
    newer = _run(42, "in_progress", None)
    _github_seq(monkeypatch, [[stopped], [stopped, newer]])
    gh = _fake_gh(monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert gh == []
    assert gates.read_ci_verdicts(store) == []
    assert "ci_verdict_stall" not in _meta(store, mint.ids["poll"])


def test_a_run_already_live_at_fire_time_holds_the_rerun(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same freshness read catches a re-run fired by hand between
    the polls: the run is live again, so the poll watches the new
    attempt — it never fires a second."""
    mint = _cut(store)
    _github_seq(
        monkeypatch,
        [
            [_run(31, "completed", "cancelled", run_attempt=1)],
            [_run(31, "in_progress", None, run_attempt=2)],
        ],
    )
    gh = _fake_gh(monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert gh == []
    assert gates.read_ci_verdicts(store) == []
    assert "ci_verdict_stall" not in _meta(store, mint.ids["poll"])


@pytest.mark.parametrize("initial_attempt", [1, 2])
@pytest.mark.parametrize(
    ("conclusion", "verdict"), [("success", "green"), ("failure", "red")]
)
def test_a_retry_verdict_seen_at_fire_time_holds_stopped_run_actions(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    initial_attempt: int,
    conclusion: str,
    verdict: str,
) -> None:
    mint = _cut(store)
    stopped = _run(31, "completed", "cancelled", run_attempt=initial_attempt)
    finished = _run(31, "completed", conclusion, run_attempt=initial_attempt + 1)
    _github_seq(monkeypatch, [[stopped], [finished]])
    gh = _fake_gh(monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert gh == []
    assert _ruling_asks(store, mint.root_id) == []
    assert gates.read_ci_verdicts(store) == []
    assert "ci_verdict_stall" not in _meta(store, mint.ids["poll"])

    # The next normal dispatch records the retry's actual verdict.
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and parks == []
    assert gates.read_ci_verdicts(store)[-1]["verdict"] == verdict
    assert gh == []
    assert _ruling_asks(store, mint.root_id) == []


def test_a_second_stop_seen_at_fire_time_is_the_hang(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The freshness read can also catch the second stop the stale list
    missed — a hand re-run's attempt 2 ended cancelled between the
    polls: the hang rung, not another fire."""
    mint = _cut(store)
    _github_seq(
        monkeypatch,
        [
            [_run(31, "completed", "cancelled", run_attempt=1)],
            [_run(31, "completed", "cancelled", run_attempt=2)],
        ],
    )
    gh = _fake_gh(monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert gh == []
    assert gates.read_ci_verdicts(store) == []
    asks = _ruling_asks(store, mint.root_id)
    assert len(asks) == 1 and "cancelled" in asks[0][1]["ask"]["context"]


def test_a_live_new_attempt_after_the_stop_is_attempt_free(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fired re-run flips the run live — the poll then waits
    attempt-free on the new attempt like any live gate (gr656644)."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_run(31, "in_progress", None, run_attempt=2)])
    gh = _fake_gh(monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert ctx.stamped["pause_parks"] == 0
    assert gh == []
    assert gates.read_ci_verdicts(store) == []


def test_poll_refuses_a_sha_already_on_prod(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr582590: a sha prod already runs is a stale cut — the poll refuses
    to record a verdict that would arm a deploy of a shipped sha."""
    mint = _cut(store)
    R.record_prod_head(store, SHA, [])
    calls = _fake_github(monkeypatch, [_run(31, "completed", "success")])
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures and "already on prod" in ctx.failures[0]
    assert gates.read_ci_verdicts(store) == []
    assert calls == []  # refused before the GitHub read


def test_poll_fails_on_a_missing_repo_or_sha(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    mint = _cut(store)
    _fake_github(monkeypatch, [], status=404)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures and "404" in ctx.failures[0]
    uncut = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": uncut.ids["poll"]})
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures and "no candidate sha" in ctx.failures[0]


def test_poll_takes_explicit_params(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _fake_github(
        monkeypatch, [_run(35, "completed", "success", head_branch="main")]
    )
    ctx = Ctx(store, {"sha": SHA, "range": "x..y", "repo": "a/b"})
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert calls[0][0] == "https://api.github.com/repos/a/b/actions/runs"
    assert gates.read_ci_verdicts(store)[-1]["range"] == "x..y"


# ── the no-run ladder (gr589270) ────────────────────────────────────


def _aged_cut(store: Store, minutes: float) -> T.PlanMint:
    """A minted pass whose cut was recorded ``minutes`` ago — the
    ladder's clock is ``meta.release.cut_at``."""
    mint = T.mint_release_pass(store)
    R.record_cut(
        store,
        mint.ids["cut"],
        "r7",
        SHA,
        RNG,
        repo="o/r",
        now=datetime.now(UTC) - timedelta(minutes=minutes),
    )
    return mint


def _poll_comments(store: Store, todo_id: int) -> list[str]:
    return [
        str(c.text)
        for c in store.chunks.list_chunks_for_ref(todo_id)
        if c.chunk_kind == "todo_comment"
    ]


def _fake_gh(
    monkeypatch: pytest.MonkeyPatch, rc: int = 0, stderr: str = ""
) -> list[list[str]]:
    calls: list[list[str]] = []

    def gh(args: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        return subprocess.CompletedProcess(args, rc, stdout="", stderr=stderr)

    monkeypatch.setattr(cvp, "_gh", gh)
    return calls


def _parks(ctx: Ctx) -> list[tuple[datetime, str]]:
    parks: list[tuple[datetime, str]] = []

    def defer(at: datetime, note: str) -> bool:
        parks.append((at, note))
        return True

    ctx.defer = defer
    return parks


def _ruling_asks(store: Store, root: int) -> list[tuple[int, dict[str, Any]]]:
    """``(id, meta)`` of the ruling asks minted under the plan root."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, meta FROM refs WHERE kind = 'todo' "
            "AND parent_id = %s AND retired_at IS NULL "
            "AND meta -> 'ask' ->> 'kind' = 'ruling' ORDER BY ref_id",
            (root,),
        ).fetchall()
    return [(int(r[0]), dict(r[1])) for r in rows]


def test_no_run_at_10_min_pends_without_stall_writes(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr589270: a push event still queueing at 10 min is ordinary
    pending — parked, no note, no dispatch, no marker."""
    mint = _aged_cut(store, 10)
    _fake_github(monkeypatch, [])
    gh = _fake_gh(monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert _poll_comments(store, mint.ids["poll"]) == []
    assert gh == []
    assert "ci_verdict_stall" not in _meta(store, mint.ids["poll"])


def test_no_run_at_21_min_posts_one_stall_note(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past 20 min the poll comments once on the poll node — a second
    tick adds none (the node marker dedupes) — and dispatches nothing."""
    mint = _aged_cut(store, 21)
    _fake_github(monkeypatch, [])
    gh = _fake_gh(monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    [note] = _poll_comments(store, mint.ids["poll"])
    assert f"no check.yml run on release/r7 for {SHA[:9]} after 20 min" in note
    assert gh == []
    assert _meta(store, mint.ids["poll"])["ci_verdict_stall"]["sha"] == SHA
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert _poll_comments(store, mint.ids["poll"]) == [note]


def test_no_run_at_41_min_dispatches_the_gate_once(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past 40 min: one ``gh workflow run check.yml --ref release/r7``
    through the fake seam — and the dispatch marker survives a second
    tick, so the gate never re-fires for the same sha."""
    mint = _aged_cut(store, 41)
    _fake_github(monkeypatch, [])
    gh = _fake_gh(monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert gh == [
        ["workflow", "run", "check.yml", "--ref", "release/r7", "--repo", "o/r"]
    ]
    comments = _poll_comments(store, mint.ids["poll"])
    assert any("after 20 min" in c for c in comments)
    assert any("workflow_dispatch" in c for c in comments)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert len(gh) == 1


def test_no_run_at_91_min_files_one_ask_on_the_plan_root(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past 90 min the note and the dispatch have fired, and one
    records-only ruling ask sits under the plan root — once."""
    mint = _aged_cut(store, 91)
    _fake_github(monkeypatch, [])
    _fake_gh(monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    asks = _ruling_asks(store, mint.root_id)
    assert len(asks) == 1
    ask_id, meta = asks[0]
    assert meta["ask"]["options"] == ["acknowledged"]
    assert meta["ask"]["blocks"] == "nothing"
    assert "no check.yml run on release/r7" in meta["ask"]["context"]
    tags = {str(t.value) for t in store.tags_for(ask_id)}
    assert {"ask-user", "showstopper", f"plan:{mint.root_id}"} <= tags
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert len(_ruling_asks(store, mint.root_id)) == 1


def test_a_run_appearing_takes_the_normal_path(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ladder only walks a confirmed absence: a run on the branch
    at any age is the ordinary verdict — no notes, no dispatch."""
    mint = _aged_cut(store, 45)
    _fake_github(monkeypatch, [_run(44, "completed", "success")])
    gh = _fake_gh(monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert gates.read_ci_verdicts(store)[-1]["verdict"] == "green"
    assert gh == []
    assert _poll_comments(store, mint.ids["poll"]) == []


def test_a_refused_dispatch_is_noted_not_looped(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 403 from ``gh workflow run`` (the token's Actions write scope
    is unverified, gr588028) is one comment plus the marker — the poll
    keeps watching, it does not loop the dispatch."""
    mint = _aged_cut(store, 45)
    _fake_github(monkeypatch, [])
    gh = _fake_gh(monkeypatch, rc=1, stderr="gh: Resource not accessible (HTTP 403)")
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert len(gh) == 1
    comments = _poll_comments(store, mint.ids["poll"])
    assert any("refused" in c and "403" in c for c in comments)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert len(gh) == 1


def test_an_unreadable_github_walks_no_rung(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``runs`` ``None`` is not a confirmed absence: past 40 min an
    unreadable GitHub is still plain pending — no note, no dispatch."""
    mint = _aged_cut(store, 45)
    _fake_github(monkeypatch, None)
    gh = _fake_gh(monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert len(parks) == 1
    assert gh == []
    assert _poll_comments(store, mint.ids["poll"]) == []


def test_a_comment_failure_after_the_dispatch_cannot_re_fire(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one-shot claim is stamped BEFORE ``gh`` runs: a comment-write
    failure after a refused dispatch still leaves the marker, so the
    next tick does not re-dispatch (the repeat-dispatch bug)."""
    mint = _aged_cut(store, 45)
    _fake_github(monkeypatch, [])
    gh = _fake_gh(monkeypatch, rc=1, stderr="gh: Resource not accessible (HTTP 403)")
    real_comment = cvp._node_comment

    def flaky_comment(store_: Any, todo_id: int, text: str, **kw: Any) -> None:
        if "gh workflow run" in text:
            raise RuntimeError("comment write failed")
        real_comment(store_, todo_id, text, **kw)

    monkeypatch.setattr(cvp, "_node_comment", flaky_comment)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert len(gh) == 1
    assert "dispatched" in _meta(store, mint.ids["poll"])["ci_verdict_stall"]
    monkeypatch.setattr(cvp, "_node_comment", real_comment)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert len(gh) == 1
    # The lost detail comment is not retried — only the note remains.
    [note] = _poll_comments(store, mint.ids["poll"])
    assert "after 20 min" in note


def test_a_failed_note_stamp_writes_neither_note_nor_marker(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The note and its marker commit in one transaction: a stamp
    failure rolls the comment back too, and the next tick posts the
    note exactly once."""
    mint = _aged_cut(store, 21)
    _fake_github(monkeypatch, [])
    _fake_gh(monkeypatch)
    real_stamp = store.stamp_ref_meta

    def flaky_stamp(ref_id: int, updates: dict[str, Any], **kw: Any) -> None:
        marker = updates.get(cvp.STALL_META_KEY, {})
        if isinstance(marker, dict) and "noted" in marker:
            raise RuntimeError("stamp failed")
        real_stamp(ref_id, updates, **kw)

    monkeypatch.setattr(store, "stamp_ref_meta", flaky_stamp)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert _poll_comments(store, mint.ids["poll"]) == []
    assert "ci_verdict_stall" not in _meta(store, mint.ids["poll"])
    monkeypatch.setattr(store, "stamp_ref_meta", real_stamp)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    [note] = _poll_comments(store, mint.ids["poll"])
    assert "after 20 min" in note


def test_an_unstampable_claim_never_invokes_gh(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The claim precedes the call: when the dispatch marker cannot
    persist, ``gh`` is not invoked at all — an unrecorded dispatch is
    the repeat-dispatch bug."""
    mint = _aged_cut(store, 45)
    _fake_github(monkeypatch, [])
    gh = _fake_gh(monkeypatch)
    real_stamp = store.stamp_ref_meta

    def flaky_stamp(ref_id: int, updates: dict[str, Any], **kw: Any) -> None:
        marker = updates.get(cvp.STALL_META_KEY, {})
        if isinstance(marker, dict) and "dispatched" in marker:
            raise RuntimeError("stamp failed")
        real_stamp(ref_id, updates, **kw)

    monkeypatch.setattr(store, "stamp_ref_meta", flaky_stamp)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert gh == []
    assert "dispatched" not in _meta(store, mint.ids["poll"])["ci_verdict_stall"]
    monkeypatch.setattr(store, "stamp_ref_meta", real_stamp)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert len(gh) == 1


def test_the_ask_and_its_marker_commit_together(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 90-min ask mints in the same transaction as the ``asked``
    marker: a stamp failure leaves no ask, and the next tick files
    exactly one."""
    mint = _aged_cut(store, 91)
    _fake_github(monkeypatch, [])
    gh = _fake_gh(monkeypatch)
    real_stamp = store.stamp_ref_meta

    def flaky_stamp(ref_id: int, updates: dict[str, Any], **kw: Any) -> None:
        marker = updates.get(cvp.STALL_META_KEY, {})
        if isinstance(marker, dict) and "asked" in marker:
            raise RuntimeError("stamp failed")
        real_stamp(ref_id, updates, **kw)

    monkeypatch.setattr(store, "stamp_ref_meta", flaky_stamp)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert _ruling_asks(store, mint.root_id) == []
    marker = _meta(store, mint.ids["poll"])["ci_verdict_stall"]
    assert "asked" not in marker and "dispatched" in marker
    monkeypatch.setattr(store, "stamp_ref_meta", real_stamp)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert len(_ruling_asks(store, mint.root_id)) == 1
    assert len(gh) == 1


# ── the live-run wait (gr656644) ────────────────────────────────────


def _aged_run(rid: int, minutes: float, status: str = "in_progress") -> dict[str, Any]:
    """A check.yml run created ``minutes`` ago, still ``status``."""
    created = (datetime.now(UTC) - timedelta(minutes=minutes)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    return _run(rid, status, None, created_at=created)


def test_a_live_run_resets_the_park_counter(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr656644: a still-running gate is an attempt-free wait — each
    park resets the shared ``pause_parks`` budget (the
    ``wait_parks``/``placement_parks`` shape), so a ~60-min soak never
    trips the six-park cap into a spent node retry."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_aged_run(40, 30)])
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert ctx.stamped["pause_parks"] == 0
    # Poll after poll parks the same way — no cap ever accrues.
    for _ in range(2):
        ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
        parks = _parks(ctx)
        cvp._dispatch(ctx, cvp.SPEC)
        assert ctx.failures == [] and len(parks) == 1
        assert ctx.stamped["pause_parks"] == 0
    assert gates.read_ci_verdicts(store) == []


def test_a_stale_rerun_verdict_wait_keeps_the_park_cap(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shared cap still bounds non-live pendings: a rerun poll
    parked on a stale pre-rerun verdict (``completed`` status) does not
    reset ``pause_parks`` — a rerun that never fired is a bounded
    pending, not an attempt-free wait."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_run(31, "completed", "failure", run_attempt=1)])
    ctx = _rerun_poll_ctx(store, mint.ids["poll"], before=1)
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert "pause_parks" not in ctx.stamped


def test_a_refused_live_park_fails_attempt_free(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A park the executor refuses while the run is still going fails
    with ``meta.attempt_free = 'ci-wait'`` — the tick re-queues the poll
    without counting a node attempt."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_run(34, "queued", None)])
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]}, defer=lambda at, note: False)
    cvp._dispatch(ctx, cvp.SPEC)
    assert len(ctx.failures) == 1 and "still pending" in ctx.failures[0]
    assert ctx.stamped["attempt_free"] == "ci-wait"


def test_a_young_live_run_files_no_ask(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under LIVE_STALL_ASK_AFTER a live run just parks — no ask, no
    marker."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_aged_run(41, 60)])
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert _ruling_asks(store, mint.root_id) == []
    assert "ci_verdict_stall" not in _meta(store, mint.ids["poll"])


def test_a_long_live_run_files_one_ask_and_keeps_watching(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past LIVE_STALL_ASK_AFTER the poll files ONE records-only ask on
    the plan root — deduped on ``ci_verdict_stall.run_asked`` — and
    keeps parking attempt-free: a wedged run pages a human without a
    retry ever being spent."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_aged_run(42, 190)])
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert ctx.stamped["pause_parks"] == 0
    asks = _ruling_asks(store, mint.root_id)
    assert len(asks) == 1
    ask_id, meta = asks[0]
    assert meta["ask"]["options"] == ["acknowledged"]
    assert meta["ask"]["blocks"] == "nothing"
    assert "still in_progress" in meta["ask"]["context"]
    tags = {str(t.value) for t in store.tags_for(ask_id)}
    assert {"ask-user", "showstopper", f"plan:{mint.root_id}"} <= tags
    marker = _meta(store, mint.ids["poll"])["ci_verdict_stall"]
    assert marker["sha"] == SHA and "run_asked" in marker
    # A second tick files no second ask and still parks, never fails.
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == [] and len(parks) == 1
    assert len(_ruling_asks(store, mint.root_id)) == 1


def test_a_failed_live_ask_leaves_no_marker_and_retries_next_tick(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ask and its ``run_asked`` marker commit in one transaction:
    a stamp failure leaves neither, and the next tick files exactly
    one."""
    mint = _cut(store)
    _fake_github(monkeypatch, [_aged_run(43, 190)])
    real_stamp = store.stamp_ref_meta

    def flaky_stamp(ref_id: int, updates: dict[str, Any], **kw: Any) -> None:
        marker = updates.get(cvp.STALL_META_KEY, {})
        if isinstance(marker, dict) and "run_asked" in marker:
            raise RuntimeError("stamp failed")
        real_stamp(ref_id, updates, **kw)

    monkeypatch.setattr(store, "stamp_ref_meta", flaky_stamp)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    parks = _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert _ruling_asks(store, mint.root_id) == []
    assert "ci_verdict_stall" not in _meta(store, mint.ids["poll"])
    assert len(parks) == 1  # a rung fault still parks, never fails
    monkeypatch.setattr(store, "stamp_ref_meta", real_stamp)
    ctx = Ctx(store, {"todo_id": mint.ids["poll"]})
    _parks(ctx)
    cvp._dispatch(ctx, cvp.SPEC)
    assert len(_ruling_asks(store, mint.root_id)) == 1


# ── release_cut / release_deploy (detached) ─────────────────────────


def _init_overlay(overlay: Path, *, remote: bool = True) -> None:
    overlay.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(overlay)], check=True)
    if remote:
        subprocess.run(
            [
                "git",
                "-C",
                str(overlay),
                "remote",
                "add",
                "deploy-helper",
                "/nonexistent",
            ],
            check=True,
        )


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "scripts" / "release").write_text("#!/bin/sh\n", encoding="utf-8")
    # The cut refuses a checkout with no deploy overlay (gr713351); this
    # one has the local overlay, the overlay tests below remove it.
    _init_overlay(root / "deploy" / "inventory")
    (root / "deploy" / ".vault-pass").write_text("x\n", encoding="utf-8")
    monkeypatch.delenv("PRECIS_OVERLAY_DIR", raising=False)
    monkeypatch.delenv("PRECIS_DEPLOY_FROM_TREE", raising=False)
    for var in (
        "PRECIS_OVERLAY_REMOTE",
        "PRECIS_DEPLOY_ALLOW_OVERLAY_DRIFT",
        "PRECIS_DEPLOY_ALLOW_STALE_OVERLAY",
    ):
        monkeypatch.delenv(var, raising=False)
    runs = tmp_path / "runs"
    runs.mkdir()
    seen: dict[str, Any] = {"argv": [], "env": []}

    def launch(
        argv: list[str],
        *,
        cwd: Path,
        log_path: Path,
        exit_file: Path,
        extra_env: dict[str, str] | None = None,
    ) -> int:
        seen["argv"].append(argv)
        seen["env"].append(extra_env)
        seen["cwd"], seen["log"], seen["exit"] = cwd, log_path, exit_file
        return 999_999

    monkeypatch.setattr(rs, "slice_root", lambda: root)
    monkeypatch.setattr(rs, "_process_identity", lambda pid: None)
    monkeypatch.setattr(rs, "_process_alive", lambda pid: True)
    monkeypatch.setattr(rc, "_run_dir", lambda: runs)
    monkeypatch.setattr(rc, "_launch", launch)
    monkeypatch.setattr(rc, "origin_repo", lambda root: "o/r")
    # The real refresh fetches origin and rewrites scripts/: the
    # tooling tests below put it back over a real git repo.
    monkeypatch.setattr(rc, "refresh_tooling", lambda root: ("abc123def", []))
    # The gone-branch preflight lists origin's branches: off unless a test says.
    monkeypatch.setattr(rc, "_origin_branch_gone", lambda root, branch: False)
    seen["root"] = root
    return seen


def _exit(seen: dict[str, Any], code: int, out: str) -> None:
    Path(seen["log"]).write_text(out, encoding="utf-8")
    Path(seen["exit"]).write_text(f"{code}\n", encoding="utf-8")


def test_release_cut_runs_cut_only_and_stamps_the_plan(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert ctx.failures == []
    assert checkout["argv"] == [
        [str(checkout["root"] / "scripts" / "release"), "--cut-only"]
    ]
    # gr675506: the cut runs under the pass marker — the ``td<root>`` handle
    # the shared row's ``pass`` carries — or scripts/release refuses it.
    assert checkout["env"] == [{"PRECIS_RELEASE_PASS": f"td{mint.root_id}"}]
    assert handle["root"] == str(checkout["root"])
    assert rc.poll(ctx, handle) is False  # still running
    _exit(
        checkout,
        0,
        f"release/r7 cut at {SHA[:9]}\nRELEASE_CUT: r7 {SHA}\nRELEASE_RANGE: {RNG}\n",
    )
    assert rc.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert ctx.stamped["release_cut"] == {
        "rN": "r7",
        "sha": SHA,
        "range": RNG,
        "repo": "o/r",
        "host": "node-a",
        "checkout": str(checkout["root"]),
    }
    assert ctx.chunks[-1][1].startswith(f"release_cut: r7 at {SHA}")
    rel = _meta(store, mint.root_id)["release"]
    assert rel["rN"] == "r7"
    assert (rel["host"], rel["checkout"]) == ("node-a", str(checkout["root"]))
    assert _meta(store, mint.ids["gate"])["gate"]["args"]["range"] == RNG


def test_release_cut_marker_is_never_empty(
    store: Store, checkout: dict[str, Any]
) -> None:
    """gr675506: a job that names no todo still carries a non-empty marker
    (its own job id) — an empty one would read as a hand session."""
    ctx = Ctx(store, {})
    handle = rc.submit(ctx, None)
    assert handle is not None and ctx.failures == []
    assert checkout["env"] == [{"PRECIS_RELEASE_PASS": "jo4242"}]


def _strip_overlay(seen: dict[str, Any]) -> None:
    shutil.rmtree(seen["root"] / "deploy")


def test_release_cut_refuses_a_checkout_with_no_overlay(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr713351 (r333): a host with no deploy inventory / .vault-pass cuts a
    release it cannot deploy — the job fails, nothing is staged or cut."""
    _strip_overlay(checkout)
    monkeypatch.setenv("PRECIS_NODE", "builder-host")
    refreshed: list[Path] = []

    def _refresh(root: Path) -> tuple[str, list[str]]:
        refreshed.append(root)
        return ("x", [])

    monkeypatch.setattr(rc, "refresh_tooling", _refresh)
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    assert rc.submit(ctx, None) is None
    assert len(ctx.failures) == 1
    msg = ctx.failures[0]
    assert "builder-host cannot deploy" in msg
    assert "scripts/prod-precis settings set release.cut_host <node>" in msg
    assert "gr713351" in msg
    assert checkout["argv"] == [] and refreshed == []
    assert R.release_of(store, mint.ids["cut"]) is None


def test_release_cut_refuses_an_overlay_with_no_vault_pass(
    store: Store, checkout: dict[str, Any]
) -> None:
    (checkout["root"] / "deploy" / ".vault-pass").unlink()
    ctx = Ctx(store, {})
    assert rc.submit(ctx, None) is None
    assert "cannot deploy" in ctx.failures[0]
    assert checkout["argv"] == []


def test_release_cut_overlay_from_the_checkout_itself(
    store: Store, checkout: dict[str, Any]
) -> None:
    assert rc.overlay_refusal(checkout["root"]) is None
    ctx = Ctx(store, {})
    assert rc.submit(ctx, None) is not None and ctx.failures == []


def test_release_cut_overlay_from_precis_overlay_dir(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = tmp_path / "private"
    _init_overlay(shared / "inventory")
    monkeypatch.setenv("PRECIS_OVERLAY_DIR", str(shared / "inventory"))
    # No .vault-pass beside it yet: still refused.
    assert rc.overlay_refusal(checkout["root"]) is not None
    (shared / ".vault-pass").write_text("x\n", encoding="utf-8")
    assert rc.overlay_refusal(checkout["root"]) is None
    ctx = Ctx(store, {})
    assert rc.submit(ctx, None) is not None and ctx.failures == []


def test_release_cut_overlay_from_the_main_checkout(
    store: Store, checkout: dict[str, Any], tmp_path: Path
) -> None:
    """The checkout is a linked worktree: the overlay lives in the main
    checkout (the parent of git's common dir), as scripts/deploy finds it."""
    main = tmp_path / "main-checkout"
    main.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        [
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
        ["worktree", "add", "-q", str(tmp_path / "wt")],
    ):
        subprocess.run(["git", "-C", str(main), *args], check=True)
    wt = tmp_path / "wt"
    _init_overlay(wt / "deploy" / "inventory")
    (wt / "deploy" / ".vault-pass").write_text("x\n", encoding="utf-8")
    assert rc.overlay_refusal(wt) is not None  # main has no overlay yet
    _init_overlay(main / "deploy" / "inventory")
    assert rc.overlay_refusal(wt) is not None  # the vault key is missing
    (main / "deploy" / ".vault-pass").write_text("x\n", encoding="utf-8")
    assert rc.overlay_refusal(wt) is None
    assert rc.overlay_refusal(main) is None


@pytest.mark.parametrize("own_repo", [False, True])
def test_release_cut_refuses_an_unsyncable_selected_overlay(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    own_repo: bool,
) -> None:
    shared = tmp_path / "private"
    overlay = shared / "inventory"
    overlay.mkdir(parents=True)
    (shared / ".vault-pass").write_text("x\n", encoding="utf-8")
    if own_repo:
        _init_overlay(overlay, remote=False)
    monkeypatch.setenv("PRECIS_OVERLAY_DIR", str(overlay))

    ctx = Ctx(store, {})
    assert rc.submit(ctx, None) is None
    want = "no 'deploy-helper' remote" if own_repo else "plain directory"
    assert want in ctx.failures[0]
    assert checkout["argv"] == []

    monkeypatch.setenv("PRECIS_DEPLOY_ALLOW_STALE_OVERLAY", "1")
    assert rc.overlay_refusal(checkout["root"]) is None


def test_release_cut_overlay_check_honours_the_legacy_escape(
    checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _strip_overlay(checkout)
    assert rc.overlay_refusal(checkout["root"]) is not None
    monkeypatch.setenv("PRECIS_DEPLOY_FROM_TREE", "")
    assert rc.overlay_refusal(checkout["root"]) is None


@pytest.mark.parametrize(
    ("code", "out", "want"),
    [
        (0, "riding release release/r6 at abc: it ships def\n", "no RELEASE_CUT line"),
        (1, "scripts/release: cannot read origin's branches\n", "exit 1"),
    ],
)
def test_release_cut_fails_without_a_cut(
    store: Store, checkout: dict[str, Any], code: int, out: str, want: str
) -> None:
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    _exit(checkout, code, out)
    assert rc.poll(ctx, handle) is True
    assert ctx.status is None and want in ctx.failures[0]
    assert R.release_of(store, mint.ids["deploy"]) is None


def test_launch_script_runs_the_named_script(
    store: Store, checkout: dict[str, Any]
) -> None:
    """``launch_script`` runs ``<root>/scripts/<script>`` — the default
    stays ``release``; ``ci_red_digest`` and ``round`` reuse the same
    detached launcher on other scripts."""
    probe = checkout["root"] / "scripts" / "ci-failed"
    probe.write_text("#!/bin/sh\n", encoding="utf-8")
    ctx = Ctx(store, {})
    handle = rc.launch_script(
        ctx, "ci_red_digest", ["445", "--probe"], script="ci-failed"
    )
    assert ctx.failures == []
    assert checkout["argv"] == [[str(probe), "445", "--probe"]]
    assert handle is not None and handle["root"] == str(checkout["root"])

    ctx = Ctx(store, {})
    assert rc.launch_script(ctx, "ci_red_digest", [], script="missing") is None
    assert "no scripts/missing in" in ctx.failures[0]


def test_release_deploy_refuses_without_approval_and_launches_with_it(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    mint = _cut(store)
    ctx = Ctx(store, {"todo_id": mint.ids["deploy"]})
    assert rd.submit(ctx, None) is None
    assert checkout["argv"] == [] and "not approved" in ctx.failures[0]

    _comment(store, mint.ids["approval"], "answer: deploy r7")
    ctx = Ctx(store, {"todo_id": mint.ids["deploy"]})
    handle = rd.submit(ctx, None)
    assert ctx.failures == []
    assert checkout["argv"] == [
        [str(checkout["root"] / "scripts" / "release"), "--deploy-only", "r7"]
    ]

    def git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        assert args[-1] == f"{PREV}..{SHA}"
        return subprocess.CompletedProcess(args, 0, stdout=f"{SHA[:12]}\n", stderr="")

    monkeypatch.setattr(rs, "_git", git)
    nxt = f"next: verify runtime, then scripts/round deploy --confirm-runtime {SHA}"
    _exit(checkout, 3, f"RELEASE_DEPLOYED: r7 {SHA} {PREV}\n{nxt}\n")
    assert rd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    rec = gates.read_prod_head(store)
    assert rec is not None and rec["head"] == SHA and rec["landed"] == [SHA[:12]]
    assert nxt in ctx.chunks[-1][1]


def test_release_deploy_fails_on_a_refused_deploy(
    store: Store, checkout: dict[str, Any]
) -> None:
    mint = _cut(store)
    _comment(store, mint.ids["approval"], "answer: deploy r7")
    ctx = Ctx(store, {"todo_id": mint.ids["deploy"]})
    handle = rd.submit(ctx, None)
    _exit(checkout, 1, "scripts/release: release/r7 is not a live recorded release\n")
    assert rd.poll(ctx, handle) is True
    assert ctx.status is None and "exit 1" in ctx.failures[0]
    assert gates.read_prod_head(store) is None


# ── the job types write the shared release.round row (gr575362) ────


def _cut_log(rn: str = "r7", sha: str = SHA) -> str:
    return (
        f"release/{rn} cut at {sha[:9]}\n"
        f"RELEASE_CUT: {rn} {sha}\n"
        f"RELEASE_RANGE: {PREV}..{sha[:12]}\n"
    )


def _seed_round(store: Store, n: int, state: str, **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "n": n,
        "branch": f"release/r{n}",
        "base": SHA,
        "state": state,
        "owner": {"host": "node-b", "checkout": "/elsewhere"},
        "state_at": "2026-01-01T00:00:00Z",
    }
    row.update(over)
    R.record_round(store, row)
    return row


def _run_cut(
    store: Store, checkout: dict[str, Any], todo_id: int, out: str | None = None
) -> Ctx:
    ctx = Ctx(store, {"todo_id": todo_id})
    handle = rc.submit(ctx, None)
    assert handle is not None and ctx.failures == []
    _exit(checkout, 0, out or _cut_log())
    assert rc.poll(ctx, handle) is True
    return ctx


def test_release_cut_poll_writes_the_shared_round_row(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    mint = T.mint_release_pass(store)
    ctx = _run_cut(store, checkout, mint.ids["cut"])
    assert ctx.status == "succeeded", ctx.failures
    row = R.read_round(store)
    rel = _meta(store, mint.root_id)["release"]
    assert row == {
        "n": 7,
        "branch": "release/r7",
        "base": SHA,
        "state": "cut",
        "owner": {"host": "node-a", "checkout": str(checkout["root"])},
        "pass": f"td{mint.root_id}",
        "state_at": rel["cut_at"],
        "cut_at": rel["cut_at"],
    }
    assert "wrote r7 cut" in ctx.chunks[-1][1]


def test_release_cut_poll_leaves_a_same_n_row_with_a_later_state(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The script's own publish already wrote r7: the job leaves it."""
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    mint = T.mint_release_pass(store)
    seeded = _seed_round(store, 7, "deployed")
    ctx = _run_cut(store, checkout, mint.ids["cut"])
    assert ctx.status == "succeeded", ctx.failures
    assert R.read_round(store) == seeded
    assert "already on record" in ctx.chunks[-1][1]


def test_release_cut_poll_leaves_a_higher_n_row(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    mint = T.mint_release_pass(store)
    seeded = _seed_round(store, 8, "cut")
    ctx = _run_cut(store, checkout, mint.ids["cut"])
    assert ctx.status == "succeeded", ctx.failures
    assert R.read_round(store) == seeded
    assert "the row is r8" in ctx.chunks[-1][1]


def test_release_cut_poll_recut_moves_a_lower_n_row(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-cut r<N+1> moves the row — the old round is over."""
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    mint = T.mint_release_pass(store)
    _seed_round(store, 6, "confirmed")
    ctx = _run_cut(store, checkout, mint.ids["cut"])
    assert ctx.status == "succeeded", ctx.failures
    row = R.read_round(store)
    assert row is not None
    assert row["n"] == 7 and row["state"] == "cut"
    assert row["owner"]["host"] == "node-a"


def test_release_cut_poll_unknown_host_writes_no_row(
    store: Store, checkout: dict[str, Any]
) -> None:
    mint = T.mint_release_pass(store)
    ctx = _run_cut(store, checkout, mint.ids["cut"])
    assert ctx.status == "succeeded", ctx.failures
    assert R.read_round(store) is None
    assert "host is unknown" in ctx.chunks[-1][1]


def _deploy_handle(store: Store, mint: T.PlanMint) -> tuple[Ctx, dict[str, Any]]:
    _comment(store, mint.ids["approval"], "answer: deploy r7")
    ctx = Ctx(store, {"todo_id": mint.ids["deploy"], "target_node": "node-a"})
    handle = rd.submit(ctx, None)
    assert handle is not None, ctx.failures
    return ctx, handle


def _cut_round_row(store: Store, checkout: dict[str, Any], mint: T.PlanMint) -> None:
    """The row ``release_cut.poll`` writes for the ``_cut`` pass."""
    R.update_round(
        store,
        {
            "n": 7,
            "branch": "release/r7",
            "base": SHA,
            "state": "cut",
            "owner": {"host": "node-a", "checkout": str(checkout["root"])},
            "pass": f"td{mint.root_id}",
        },
        create=True,
        now=datetime(2026, 1, 1, tzinfo=UTC),
    )


@pytest.mark.parametrize("code", [0, 3], ids=["exit0", "exit3"])
def test_release_deploy_poll_advances_the_row(
    store: Store,
    checkout: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    code: int,
) -> None:
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    mint = _cut(store, host="node-a", checkout=str(checkout["root"]))
    _cut_round_row(store, checkout, mint)
    ctx, handle = _deploy_handle(store, mint)
    _exit(checkout, code, f"RELEASE_DEPLOYED: r7 {SHA} {PREV}\n")
    assert rd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    row = R.read_round(store)
    assert row is not None
    assert row["state"] == "deployed"
    assert row["state_at"] > "2026-01-01T00:00:00Z"
    assert row["deploy"]["sha"] == SHA
    assert row["deploy"]["rollout_at"].endswith("Z")
    assert row["owner"] == {"host": "node-a", "checkout": str(checkout["root"])}


def test_release_deploy_poll_never_creates_a_row(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    mint = _cut(store, host="node-a", checkout=str(checkout["root"]))
    ctx, handle = _deploy_handle(store, mint)
    _exit(checkout, 0, f"RELEASE_DEPLOYED: r7 {SHA} {PREV}\n")
    assert rd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert R.read_round(store) is None
    assert "no row on record" in ctx.chunks[-1][1]


def test_release_deploy_poll_never_lowers_a_terminal_row(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    mint = _cut(store, host="node-a", checkout=str(checkout["root"]))
    seeded = _seed_round(store, 7, "confirmed")
    ctx, handle = _deploy_handle(store, mint)
    _exit(checkout, 0, f"RELEASE_DEPLOYED: r7 {SHA} {PREV}\n")
    assert rd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert R.read_round(store) == seeded
    assert "not a move forward" in ctx.chunks[-1][1]


def test_release_deploy_poll_omits_a_guessed_sha_without_a_deployed_line(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No ``RELEASE_DEPLOYED`` line: the row still advances to ``deployed``
    (the rollout did happen), but it guesses no ``deploy.sha`` — the plan's
    sha is not the deployed head — and writes no ``rollout_at`` that is
    really the poll time. ``pinned_deploy_sha`` then falls back to the
    prod head."""
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    mint = _cut(store, host="node-a", checkout=str(checkout["root"]))
    _cut_round_row(store, checkout, mint)
    ctx, handle = _deploy_handle(store, mint)
    _exit(checkout, 3, "rollout already done\n")
    assert rd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    row = R.read_round(store)
    assert row is not None
    assert row["state"] == "deployed"
    assert row["state_at"] > "2026-01-01T00:00:00Z"
    dep = row.get("deploy") or {}
    assert "sha" not in dep and "rollout_at" not in dep


def test_release_deploy_poll_survives_a_release_of_db_error(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``release_of`` sits inside the round write's try: a database error
    there is a summary note, never a job failure after a rollout."""
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    mint = _cut(store, host="node-a", checkout=str(checkout["root"]))
    _cut_round_row(store, checkout, mint)
    ctx, handle = _deploy_handle(store, mint)
    _exit(checkout, 3, "rollout already done\n")

    def boom(store: Store, todo_id: int) -> None:
        raise OSError("db gone")

    monkeypatch.setattr(R, "release_of", boom)
    assert rd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert "release.round not advanced" in ctx.chunks[-1][1]


# ── release_cut supersedes the clone's stale local round (td575911) ──


def _local_round(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    releases: Any = (),
    *,
    open_: bool = True,
    write: bool = True,
) -> None:
    """The clone's own ``precis-round/round.json``, patched in through the
    ``rc._round_json_path`` seam: ``releases=None`` is no git answer (no
    local record), a ``str`` is written raw (an unparsable file),
    ``write=False`` returns the path but leaves the file missing."""
    if releases is None:
        monkeypatch.setattr(rc, "_round_json_path", lambda root: None)
        return
    path = tmp_path / "precis-round" / "round.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if write:
        text = (
            releases
            if isinstance(releases, str)
            else json.dumps({"n": 1, "open": open_, "releases": releases})
        )
        path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(rc, "_round_json_path", lambda root: path)


def _stale_record(n: int = 7, **over: Any) -> dict[str, Any]:
    """The local ``round.json`` record a dead deploy leaves behind —
    ``scripts/round supersede``'s preconditions."""
    rec: dict[str, Any] = {
        "branch": f"release/r{n}",
        "n": n,
        "base": SHA,
        "state": "deployed",
        "deployment": {
            "sha": SHA,
            "started_at": "2026-11-06T10:00:00Z",
            "rollout_at": "2026-11-06T10:05:00Z",
        },
    }
    rec.update(over)
    return rec


def _walk_superseded_cut(
    store: Store, checkout: dict[str, Any], mint: T.PlanMint
) -> Ctx:
    """The whole supersede -> cut walk: submit launches ``round
    supersede``, exit 0 swaps the handle onto the ``--cut-only`` launch,
    a cut log succeeds the job."""
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle.get("phase") == "supersede"
    _exit(checkout, 0, "r7 superseded (origin/prod abc is past def)\n")
    assert rc.poll(ctx, handle) is False
    _exit(checkout, 0, _cut_log())
    assert rc.poll(ctx, handle) is True
    return ctx


def test_stale_local_round_reads_the_one_supersedable_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _local_round(tmp_path, monkeypatch, [_stale_record()])
    assert rc._stale_local_round(tmp_path) == 7
    _local_round(tmp_path, monkeypatch, [_stale_record(), _stale_record(n=8)])
    assert rc._stale_local_round(tmp_path) is None  # two candidates: not "the one"
    _local_round(tmp_path, monkeypatch, "{not json")
    assert rc._stale_local_round(tmp_path) is None


def test_stale_local_round_counts_a_failed_record_whose_rollout_launched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr724696: ``failed`` with a launched journal is not terminal —
    ``scripts/release`` resumes it — so it is a supersede candidate like
    ``deployed``. A ``failed`` record that never launched is terminal and
    is not."""
    launched = {"sha": SHA, "started_at": "2026-11-17T22:43:00Z", "started_epoch": 5}
    _local_round(
        tmp_path, monkeypatch, [_stale_record(state="failed", deployment=launched)]
    )
    assert rc._stale_local_round(tmp_path) == 7
    never = {"sha": SHA, "started_at": "2026-11-17T22:43:00Z"}
    _local_round(
        tmp_path, monkeypatch, [_stale_record(state="failed", deployment=never)]
    )
    assert rc._stale_local_round(tmp_path) is None


def test_release_cut_supersedes_a_failed_corpse_a_later_release_confirmed(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr724696, the r333 shape: the cut host still holds r7 ``failed``
    with a launched rollout, the shared row says r8 confirmed. The cut's
    first act is ``scripts/round supersede r7`` — it used to launch the
    cut, which resumed r7 and reported its old base as the cut."""
    script = _round_script(checkout)
    launched = {"sha": SHA, "started_at": "2026-11-17T22:43:00Z", "started_epoch": 5}
    _local_round(
        tmp_path, monkeypatch, [_stale_record(state="failed", deployment=launched)]
    )
    _seed_round(store, 8, "confirmed")
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert ctx.failures == []
    assert handle is not None and handle["phase"] == "supersede"
    assert checkout["argv"] == [[str(script), "supersede", "r7"]]


def _fake_ancestry(
    monkeypatch: pytest.MonkeyPatch, contained: set[tuple[str, str]]
) -> None:
    """``git merge-base --is-ancestor <older> <newer>`` in the checkout:
    exit 0 for the pairs in ``contained``, 1 for the rest."""
    real_git = rs._git

    def git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        if args[:2] != ["merge-base", "--is-ancestor"]:
            return real_git(args, cwd)
        rc_ = 0 if (args[2], args[3]) in contained else 1
        return subprocess.CompletedProcess(args, rc_, stdout="", stderr="")

    monkeypatch.setattr(rs, "_git", git)


def test_release_cut_refuses_a_reported_cut_that_lacks_the_asked_sha(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr724696: the pass asked for A; ``scripts/release`` exited 0 with
    ``RELEASE_CUT: r7 <SHA>`` and SHA does not contain A — a resumed
    stale record. The job fails naming it; nothing is recorded on the
    plan or in the round row."""
    a = "a" * 40
    mint = T.mint_release_pass(store, main_sha=a)
    _release_target(store, mint.root_id, a, [a[:12]])
    _fake_ancestry(monkeypatch, set())
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and ctx.failures == []
    _exit(checkout, 0, _cut_log())
    assert rc.poll(ctx, handle) is True
    assert ctx.status is None
    assert f"does not contain the asked {a[:9]}" in ctx.failures[0]
    assert "scripts/round supersede r7" in ctx.failures[0]
    assert ctx.stamped["cut_refusal"]["class"] == rc.REFUSAL_STALE_RECORD
    assert R.release_of(store, mint.ids["deploy"]) is None
    assert R.read_round(store) is None


def test_release_cut_refuses_a_reported_cut_prod_already_holds(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr724696: a tip cut (no ``--sha``) reporting a sha origin/prod
    contains is a shipped release's record, not a cut."""
    mint = T.mint_release_pass(store)
    _fake_ancestry(monkeypatch, {(SHA, "refs/remotes/origin/prod")})
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None
    _exit(checkout, 0, _cut_log())
    assert rc.poll(ctx, handle) is True
    assert ctx.status is None
    assert "origin/prod already contains" in ctx.failures[0]
    assert R.release_of(store, mint.ids["deploy"]) is None


def test_release_cut_records_a_cut_that_contains_the_asked_sha(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The honest cases pass: the reported sha contains the asked one and
    prod does not hold it; git unable to answer (exit 128) proves nothing."""
    a = "a" * 40
    mint = T.mint_release_pass(store, main_sha=a)
    _release_target(store, mint.root_id, a, [a[:12]])
    _fake_ancestry(monkeypatch, {(a, SHA)})
    ctx = _run_cut(store, checkout, mint.ids["cut"])
    assert ctx.status == "succeeded", ctx.failures

    def unknown(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 128, stdout="", stderr="bad object")

    monkeypatch.setattr(rs, "_git", unknown)
    assert rc._stale_cut({"cut_argv": ["--cut-only", "--sha", a]}, "r7", SHA) is None
    # a handle persisted before the check existed carries no cut_argv
    _fake_ancestry(monkeypatch, set())
    assert rc._stale_cut({"root": str(checkout["root"])}, "r7", SHA) is None


def test_release_cut_checks_the_asked_sha_after_a_retire_phase(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The supersede phase swaps a fresh handle in; the asked ``--sha``
    must ride along or the cut after it goes unchecked (gr724696)."""
    a = "a" * 40
    _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_stale_record()])
    _seed_round(store, 7, "confirmed")
    mint = T.mint_release_pass(store, main_sha=a)
    _release_target(store, mint.root_id, a, [a[:12]])
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle["phase"] == "supersede"
    _exit(checkout, 0, "r7 superseded (origin/prod abc is past def)\n")
    assert rc.poll(ctx, handle) is False
    assert checkout["argv"][-1][1:] == ["--cut-only", "--sha", a]
    _fake_ancestry(monkeypatch, set())
    _exit(checkout, 0, _cut_log("r8"))
    assert rc.poll(ctx, handle) is True
    assert ctx.status is None
    assert f"does not contain the asked {a[:9]}" in ctx.failures[0]


def test_release_cut_passes_the_shared_rows_number_as_the_floor(
    store: Store, checkout: dict[str, Any]
) -> None:
    """gr714067: the cut launch carries ``PRECIS_ROUND_FLOOR`` — the
    shared row's ``n`` — so ``scripts/round`` never mints an abandoned
    release's number again; no row, no floor."""
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    assert rc.pass_env(ctx) == {"PRECIS_RELEASE_PASS": f"td{mint.root_id}"}
    _seed_round(store, 333, "abandoned")
    assert rc.pass_env(ctx) == {
        "PRECIS_RELEASE_PASS": f"td{mint.root_id}",
        "PRECIS_ROUND_FLOOR": "333",
    }


def test_release_cut_supersedes_a_stale_local_round_when_prod_moved_past_it(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The clone's record says r7 deployed, the shared row says r7
    confirmed by another clone — prod moved past it. The cut's first act
    is the record-only ``scripts/round supersede r7`` (the shared row
    untouched — ``PRECIS_GRIPE_NOTE=0`` skips the publish), then the cut."""
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    script = _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_stale_record()])
    _seed_round(store, 7, "confirmed")
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert ctx.failures == []
    assert handle is not None and handle["phase"] == "supersede"
    assert checkout["argv"] == [[str(script), "supersede", "r7"]]
    assert checkout["env"] == [{"PRECIS_GRIPE_NOTE": "0"}]

    _exit(checkout, 0, "r7 superseded (origin/prod abc is past def)\n")
    assert rc.poll(ctx, handle) is False  # swapped onto the cut
    assert checkout["argv"][-1] == [
        str(checkout["root"] / "scripts" / "release"),
        "--cut-only",
    ]
    assert "PRECIS_GRIPE_NOTE" not in (checkout["env"][-1] or {})
    assert "superseded stale local r7" in ctx.chunks[-1][1]

    _exit(checkout, 0, _cut_log())
    assert rc.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert "superseded stale local r7, prod moved past it" in ctx.chunks[-1][1]
    assert ctx.stamped["stale_round_superseded"] == {"n": 7}


def test_release_cut_supersede_leaves_the_shared_row_unchanged(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_stale_record()])
    _seed_round(store, 7, "confirmed")
    before = R._round_raw(store)
    mint = T.mint_release_pass(store)
    ctx = _walk_superseded_cut(store, checkout, mint)
    assert ctx.status == "succeeded", ctx.failures
    assert R._round_raw(store) == before


def test_release_cut_supersedes_when_a_later_round_is_confirmed(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A confirmed LATER round also proves prod moved past r7 — a
    coordinator released r7 and r8 by hand. The supersede names the
    local record's number."""
    script = _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_stale_record()])
    _seed_round(store, 8, "confirmed")
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert ctx.failures == []
    assert handle is not None and handle["phase"] == "supersede"
    assert checkout["argv"] == [[str(script), "supersede", "r7"]]


def test_release_cut_without_a_shared_row_launches_the_cut_as_today(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _local_round(tmp_path, monkeypatch, [_stale_record()])
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    assert rc.submit(ctx, None) is not None
    assert checkout["argv"] == [
        [str(checkout["root"] / "scripts" / "release"), "--cut-only"]
    ]


def test_release_cut_with_a_smaller_shared_n_does_not_supersede(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _local_round(tmp_path, monkeypatch, [_stale_record()])
    _seed_round(store, 6, "confirmed")
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    assert rc.submit(ctx, None) is not None
    assert checkout["argv"] == [
        [str(checkout["root"] / "scripts" / "release"), "--cut-only"]
    ]


@pytest.mark.parametrize(
    "state", ["cut", "deploying", "deployed", "superseded", "abandoned"]
)
def test_release_cut_with_a_non_terminal_shared_state_does_not_supersede(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    """Only ``confirmed`` proves the release rolled out elsewhere; every
    other shared state — the open lifecycle, a rollout journal, the
    non-proof terminals — launches the cut as today."""
    _local_round(tmp_path, monkeypatch, [_stale_record()])
    _seed_round(store, 7, state)
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    assert rc.submit(ctx, None) is not None
    assert checkout["argv"] == [
        [str(checkout["root"] / "scripts" / "release"), "--cut-only"]
    ]


def test_release_cut_with_a_live_release_deploy_job_does_not_supersede(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live ``release_deploy`` job may still land its own ``deployed``
    write — the supersede waits. A terminal one does not block."""
    script = _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_stale_record()])
    _seed_round(store, 7, "confirmed")
    mint = T.mint_release_pass(store)
    job = store.insert_ref(
        kind="job",
        slug=None,
        title="release_deploy job",
        meta={"job_type": "release_deploy"},
        parent_id=mint.ids["deploy"],
    )
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    assert rc.submit(ctx, None) is not None
    assert checkout["argv"] == [
        [str(checkout["root"] / "scripts" / "release"), "--cut-only"]
    ]

    store.add_tag(
        int(job.id),
        Tag.closed("STATUS", "succeeded"),
        set_by="system",
        replace_prefix=True,
    )
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle["phase"] == "supersede"
    assert checkout["argv"][-1] == [str(script), "supersede", "r7"]


def test_release_cut_supersede_failure_fails_the_job_and_cuts_nothing(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_stale_record()])
    _seed_round(store, 7, "confirmed")
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle["phase"] == "supersede"
    _exit(
        checkout,
        1,
        "scripts/round: supersede refused — origin/prod does not contain "
        "r7's pinned sha — a partial rollout\n",
    )
    assert rc.poll(ctx, handle) is True
    assert len(ctx.failures) == 1
    assert "no cut launched" in ctx.failures[0]
    assert "does not contain" in ctx.failures[0]  # the log tail
    assert len(checkout["argv"]) == 1  # only the supersede launch


def test_release_cut_supersede_launch_failure_cuts_nothing(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_stale_record()])
    _seed_round(store, 7, "confirmed")
    mint = T.mint_release_pass(store)

    def boom(argv: list[str], **_kw: Any) -> int:
        checkout["argv"].append(argv)
        raise OSError("exec denied")

    monkeypatch.setattr(rc, "_launch", boom)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    assert rc.submit(ctx, None) is None
    assert len(ctx.failures) == 1 and "launch failed" in ctx.failures[0]
    assert checkout["argv"] == [[str(script), "supersede", "r7"]]  # one attempt


def test_release_cut_factory_off_runs_nothing(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_FACTORY", "off")
    _local_round(tmp_path, monkeypatch, [_stale_record()])
    _seed_round(store, 7, "confirmed")
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    assert rc.submit(ctx, None) is None
    assert "factory is off" in ctx.failures[0]
    assert checkout["argv"] == []


@pytest.mark.parametrize(
    ("releases", "open_", "write"),
    [
        pytest.param(None, True, True, id="no-local-record"),
        pytest.param("{not json", True, True, id="unparsable"),
        pytest.param([], True, False, id="file-missing"),
        pytest.param([_stale_record()], False, True, id="closed-round"),
        pytest.param([_stale_record(state="confirmed")], True, True, id="confirmed"),
        pytest.param([_stale_record(state="superseded")], True, True, id="superseded"),
        pytest.param([_stale_record(state="abandoned")], True, True, id="abandoned"),
        pytest.param(
            [
                _stale_record(
                    deployment={
                        "sha": SHA,
                        "rollout_at": "2026-11-06T10:05:00Z",
                        "runtime_confirmed_at": "2026-11-06T11:00:00Z",
                    }
                )
            ],
            True,
            True,
            id="runtime-confirmed",
        ),
        pytest.param(
            [_stale_record(state="deploying", cut_pending=True)],
            True,
            True,
            id="cut-pending",
        ),
    ],
)
def test_release_cut_leaves_a_local_record_that_is_not_stale(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    releases: Any,
    open_: bool,
    write: bool,
) -> None:
    """Every non-stale local shape — no record, a missing or unparsable
    file, a closed round, a terminal or runtime-confirmed record, and a
    pending cut — is left alone: no supersede, the cut launches as
    today even with a shared confirmed r7 row. The open-record case the
    confirmed row would dispute is the dead-round preflight's own
    parametrized block below."""
    _seed_round(store, 7, "confirmed")
    _local_round(tmp_path, monkeypatch, releases, open_=open_, write=write)
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle.get("phase") is None
    assert checkout["argv"] == [
        [str(checkout["root"] / "scripts" / "release"), "--cut-only"]
    ]


# ── release_cut abandons the dropped pass's open round (gr612091) ────


def _open_record(n: int = 7, **over: Any) -> dict[str, Any]:
    """The local ``round.json`` record a dropped pass leaves behind: an
    open (``cut``) record ``scripts/round cut --abandon`` retires."""
    rec: dict[str, Any] = {
        "branch": f"release/r{n}",
        "n": n,
        "base": SHA,
        "state": "cut",
    }
    rec.update(over)
    return rec


def test_release_cut_abandons_a_dead_open_round(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr612091: the pass that cut r7 ended won't-do, ``release_poll``
    stamped the shared row ``abandoned`` — but the clone's ``round.json``
    record and the origin branch still read in flight to
    ``scripts/release``. The cut's first act is the detached
    ``scripts/round cut --abandon`` (the shared row untouched —
    ``PRECIS_GRIPE_NOTE=0``), then the cut."""
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    script = _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_open_record()])
    _seed_round(store, 7, "abandoned")
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert ctx.failures == []
    assert handle is not None and handle["phase"] == "abandon"
    assert checkout["argv"] == [[str(script), "cut", "--abandon"]]
    assert checkout["env"] == [{"PRECIS_GRIPE_NOTE": "0"}]

    _exit(checkout, 0, "release/r7 abandoned (abc is on main) — deleted on origin\n")
    assert rc.poll(ctx, handle) is False  # swapped onto the cut
    assert checkout["argv"][-1] == [
        str(checkout["root"] / "scripts" / "release"),
        "--cut-only",
    ]
    assert "PRECIS_GRIPE_NOTE" not in (checkout["env"][-1] or {})
    # the swapped-in cut carries the pass marker (the retire phase does not
    # cut) and numbers past the dead r7 (gr714067)
    assert checkout["env"][-1] == {
        "PRECIS_RELEASE_PASS": f"td{mint.root_id}",
        "PRECIS_ROUND_FLOOR": "7",
    }
    assert "abandoned dead local r7" in ctx.chunks[-1][1]
    row = R.read_round(store)  # the retire phase left the shared row alone
    assert row is not None and (row["n"], row["state"]) == (7, "abandoned")

    _exit(checkout, 0, _cut_log("r8"))
    assert rc.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert "abandoned dead local r7" in ctx.chunks[-1][1]
    assert ctx.stamped["dead_round_abandoned"] == {"n": 7}
    row = R.read_round(store)
    assert row is not None and (row["n"], row["state"]) == (8, "cut")


def test_release_cut_replaces_the_dead_row_when_its_number_is_cut_again(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr714067: r7 was abandoned under another pass and a cut reports r7
    again (a checkout without the floor). The row used to stay
    ``abandoned`` — "the script's publish wins", and none came — through
    the new release's deploy; now it tracks the new cut."""
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    mint = T.mint_release_pass(store)
    _seed_round(store, 7, "abandoned", **{"pass": "td1000000"})
    ctx = _run_cut(store, checkout, mint.ids["cut"])
    assert ctx.status == "succeeded", ctx.failures
    assert "wrote r7 cut over the dead row (abandoned, td1000000)" in ctx.chunks[-1][1]
    row = R.read_round(store)
    assert row is not None
    assert (row["state"], row["pass"]) == ("cut", f"td{mint.root_id}")
    assert row["owner"] == {"host": "node-a", "checkout": str(checkout["root"])}


@pytest.mark.parametrize("state", ["abandoned", "superseded", "confirmed", "failed"])
def test_release_cut_abandons_on_every_terminal_shared_state(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    """Every terminal shared row at the local record's number — not just
    the dropped-pass ``abandoned`` — proves the open record dead
    (``failed`` carries no deploy journal: a rollout that never
    launched)."""
    script = _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_open_record()])
    _seed_round(store, 7, state)
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle["phase"] == "abandon"
    assert checkout["argv"] == [[str(script), "cut", "--abandon"]]


@pytest.mark.parametrize(
    "row",
    [
        pytest.param({"n": 8, "state": "cut"}, id="higher-n"),
        pytest.param(
            {"n": 7, "state": "cut", "branch": "release/r8"}, id="branch-diff"
        ),
    ],
)
def test_release_cut_abandons_a_disputed_open_round(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    row: dict[str, Any],
) -> None:
    """``scripts/release``'s shared-row filter, mirrored job-side: a row
    at a higher number, or the same number naming another branch,
    disputes the local open record the same as a terminal state."""
    script = _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_open_record()])
    _seed_round(
        store,
        int(row["n"]),
        str(row["state"]),
        **{k: v for k, v in row.items() if k not in ("n", "state")},
    )
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle["phase"] == "abandon"
    assert checkout["argv"] == [[str(script), "cut", "--abandon"]]


@pytest.mark.parametrize(
    "row",
    [
        pytest.param({"n": 7, "state": "cut"}, id="same-row-cut"),
        pytest.param({"n": 7, "state": "green"}, id="same-row-green"),
        pytest.param(
            {
                "n": 7,
                "state": "failed",
                "deploy": {"sha": SHA, "rollout_at": "2026-11-06T10:05:00Z"},
            },
            id="failed-partial-rollout",
        ),
        pytest.param({"n": 6, "state": "abandoned"}, id="lower-n"),
    ],
)
def test_release_cut_leaves_an_undisputed_open_round(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    row: dict[str, Any],
) -> None:
    """No dispute, no abandon: a same-``n`` row still in the lifecycle
    (the live cut or a launched rollout's live partial), a lower-``n``
    row — the cut launches as today and ``scripts/release``'s resume
    path decides."""
    _local_round(tmp_path, monkeypatch, [_open_record()])
    _seed_round(
        store,
        int(row["n"]),
        str(row["state"]),
        **{k: v for k, v in row.items() if k not in ("n", "state")},
    )
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle.get("phase") is None
    assert checkout["argv"] == [
        [str(checkout["root"] / "scripts" / "release"), "--cut-only"]
    ]


@pytest.mark.parametrize(
    ("releases", "row"),
    [
        pytest.param(None, {"n": 7, "state": "abandoned"}, id="no-local-record"),
        pytest.param(
            [_open_record(cut_pending=True)],
            {"n": 7, "state": "abandoned"},
            id="cut-pending",
        ),
        pytest.param(
            [_open_record(), _open_record(n=8)],
            {"n": 7, "state": "abandoned"},
            id="two-open-records",
        ),
        pytest.param(
            [_open_record()],
            None,
            id="no-shared-row",
        ),
    ],
)
def test_release_cut_leaves_an_open_round_without_evidence(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    releases: Any,
    row: dict[str, Any] | None,
) -> None:
    """The abandon needs BOTH halves: a single open local record and a
    shared row that disputes it. No record, a pending cut (live work
    ``scripts/release`` adopts), several open records, or no shared row
    at all launches the cut as today."""
    if row is not None:
        _seed_round(store, int(row["n"]), str(row["state"]))
    _local_round(tmp_path, monkeypatch, releases)
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle.get("phase") is None
    assert checkout["argv"] == [
        [str(checkout["root"] / "scripts" / "release"), "--cut-only"]
    ]


def _carried_refusal(branch: str = "release/r7") -> str:
    """``scripts/round cut --abandon``'s carried-head refusal log."""
    return (
        f"scripts/round: abandon refused — {branch} carries commits not on "
        "origin/main — forward them to main before abandoning:\n"
        "abc1234 fix: carried pick\n"
    )


def _fake_tooling_git(
    checkout: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    *,
    heads: dict[str, str] | None = None,
    push_rc: int = 0,
) -> list[list[str]]:
    """``rc._tooling_git`` recording calls: an ``ls-remote`` answers with
    the sha ``heads`` holds for the asked ref (a ref it does not name is
    absent), a ``push`` exits ``push_rc``. The dict is read at call time
    — a test mutates it to move a remote ref mid-walk."""
    remote = {"refs/heads/release/r7": SHA}
    remote.update(heads or {})
    calls: list[list[str]] = []

    def fake(root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
        if args[0] == "ls-remote":
            calls.append(args)
            sha = remote.get(args[-1], "")
            out = f"{sha}\t{args[-1]}\n" if sha else ""
            return subprocess.CompletedProcess(args, 0, out, "")
        if args[0] == "push":
            calls.append(args)
            return subprocess.CompletedProcess(
                args, push_rc, "", "lease lost" if push_rc else ""
            )
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(rc, "_tooling_git", fake)
    return calls


def test_release_cut_abandon_of_a_carried_head_deletes_the_branch(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr813027: ``cut --abandon`` refuses a release head carrying commits
    main lacks (the automatic carry's picks). The record is already
    shared-row dead — the pass is dropped — so the job deletes the branch
    on origin itself and re-runs the verb once; the absent-branch path
    marks the record, then the cut. The delete leases against the tip
    preflight captured (the retry re-reads nothing), and a gated/prod
    that do not dangle at the deleted tip are left alone."""
    script = _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_open_record()])
    _seed_round(store, 7, "abandoned")
    calls = _fake_tooling_git(
        checkout,
        monkeypatch,
        heads={"refs/heads/gated": "e" * 40, "refs/heads/prod": "d" * 40},
    )
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle["phase"] == "abandon"
    assert handle["phase_branch"] == "release/r7"
    assert handle["phase_branch_tip"] == SHA
    _exit(checkout, 1, _carried_refusal())
    assert rc.poll(ctx, handle) is False  # branch deleted, abandon re-running
    assert calls == [
        ["ls-remote", "--heads", "origin", "refs/heads/release/r7"],
        ["ls-remote", "--heads", "origin", "refs/heads/gated"],
        ["ls-remote", "--heads", "origin", "refs/heads/prod"],
        [
            "push",
            "-q",
            f"--force-with-lease=refs/heads/release/r7:{SHA}",
            "origin",
            ":refs/heads/release/r7",
        ],
    ]  # one ls-remote of the branch — the submit-time capture; no restore
    assert checkout["argv"][-1] == [str(script), "cut", "--abandon"]
    assert checkout["env"][-1] == {"PRECIS_GRIPE_NOTE": "0"}
    assert any("deleted it on origin" in text for _k, text in ctx.chunks)

    _exit(checkout, 0, "release/r7 is not on origin — marking the record abandoned\n")
    assert rc.poll(ctx, handle) is False  # swapped onto the cut
    assert checkout["argv"][-1] == [
        str(checkout["root"] / "scripts" / "release"),
        "--cut-only",
    ]
    assert "abandoned dead local r7" in ctx.chunks[-1][1]

    _exit(checkout, 0, _cut_log("r8"))
    assert rc.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert ctx.stamped["dead_round_abandoned"] == {"n": 7}


def test_release_cut_carried_head_delete_leases_the_preflight_tip(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The delete's lease is the tip preflight captured, never a fresh
    read: a replacement tip pushed after the refusal is NOT the tip
    being deleted — the lease names the refused tip, the push refuses
    it, a human decides the raced branch."""
    replaced = "b" * 40
    _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_open_record()])
    _seed_round(store, 7, "abandoned")
    heads = {"refs/heads/release/r7": SHA}
    calls = _fake_tooling_git(checkout, monkeypatch, heads=heads)
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle["phase_branch_tip"] == SHA
    heads["refs/heads/release/r7"] = replaced  # a racing push, post-refusal
    _exit(checkout, 1, _carried_refusal())
    assert rc.poll(ctx, handle) is False
    assert [c for c in calls if c[0] == "push"] == [
        [
            "push",
            "-q",
            f"--force-with-lease=refs/heads/release/r7:{SHA}",
            "origin",
            ":refs/heads/release/r7",
        ]
    ]


def test_release_cut_carried_head_refusal_for_another_branch_deletes_nothing(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal's branch must BE the checked record's branch: a log
    naming another release deletes nothing — the job fails with the
    refusal as before."""
    _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_open_record()])
    _seed_round(store, 7, "abandoned")
    calls = _fake_tooling_git(checkout, monkeypatch)
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle["phase_branch"] == "release/r7"
    _exit(checkout, 1, _carried_refusal("release/r8"))
    assert rc.poll(ctx, handle) is True
    assert len(ctx.failures) == 1
    assert "no cut launched" in ctx.failures[0]
    assert not [c for c in calls if c[0] == "push"]
    assert any("not this phase's checked branch" in t for _k, t in ctx.chunks)


def test_release_cut_abandon_failure_still_fails_the_job_and_cuts_nothing(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal that is not the carried head — a deployment journal —
    still fails the job with the log tail; nothing is deleted, no cut
    launches."""
    _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_open_record()])
    _seed_round(store, 7, "abandoned")
    calls = _fake_tooling_git(checkout, monkeypatch)
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle["phase"] == "abandon"
    _exit(
        checkout,
        1,
        "scripts/round: abandon refused — deployment journal exists — "
        "resume `scripts/round deploy`, do not abandon partial rollout\n",
    )
    assert rc.poll(ctx, handle) is True
    assert len(ctx.failures) == 1
    assert "no cut launched" in ctx.failures[0]
    assert "deployment journal" in ctx.failures[0]  # the log tail
    assert not [c for c in calls if c[0] == "push"]  # nothing deleted
    assert len(checkout["argv"]) == 1  # only the abandon launch


def test_release_cut_carried_head_delete_failure_fails_the_job(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The carried-head exit is best-effort: a lease-lost or failed
    delete leaves the refusal in place — the job fails with the log
    tail as before (a human still decides a raced branch)."""
    _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_open_record()])
    _seed_round(store, 7, "abandoned")
    calls = _fake_tooling_git(checkout, monkeypatch, push_rc=1)
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle["phase"] == "abandon"
    _exit(checkout, 1, _carried_refusal())
    assert rc.poll(ctx, handle) is True
    assert len(ctx.failures) == 1
    assert "no cut launched" in ctx.failures[0]
    assert "not on origin/main" in ctx.failures[0]
    # the tip capture, the gated/prod reads, the failed delete
    assert len(calls) == 4
    assert len(checkout["argv"]) == 1  # no re-run, no cut


def test_release_cut_carried_head_retry_is_once(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The branch back with a carried head again (a racing push) fails
    the job — the exit deletes at most once per abandon phase."""
    _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_open_record()])
    _seed_round(store, 7, "abandoned")
    calls = _fake_tooling_git(checkout, monkeypatch)
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle["phase"] == "abandon"
    _exit(checkout, 1, _carried_refusal())
    assert rc.poll(ctx, handle) is False
    assert len(calls) == 4
    _exit(checkout, 1, _carried_refusal())
    assert rc.poll(ctx, handle) is True
    assert len(ctx.failures) == 1
    assert "no cut launched" in ctx.failures[0]
    assert len(calls) == 4  # no second delete
    assert len(checkout["argv"]) == 2  # the abandon and its one re-run


def test_release_cut_carried_head_retry_restores_tooling_when_the_relaunch_fails(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exit's re-launch is a fresh detached run: when ITS launch
    fails, the phase's tooling debt is owed back before the job ends
    (gr620480) — the restore must not be skipped on this path."""
    _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_open_record()])
    _seed_round(store, 7, "abandoned")
    _fake_tooling_git(checkout, monkeypatch)
    restored: list[tuple[Path, list[str]]] = []
    monkeypatch.setattr(
        rc, "restore_tooling", lambda root, added: restored.append((root, added))
    )
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle["phase"] == "abandon"

    def failed_relaunch(ctx_: Ctx, name: str, args: list[str], **kw: Any) -> None:
        ctx_.record_failure(f"{name}: launch failed: rigged")

    monkeypatch.setattr(rc, "launch_script", failed_relaunch)
    handle["tooling_added"] = ["scripts/lib/carried.py"]  # the staged debt
    _exit(checkout, 1, _carried_refusal())
    assert rc.poll(ctx, handle) is True
    assert any("launch failed" in f for f in ctx.failures)
    assert restored == [(Path(handle["root"]), ["scripts/lib/carried.py"])]


def test_release_cut_carried_head_drop_restores_a_dangling_gated(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deploy refused before any rollout (gr730609) leaves
    ``origin/gated`` ON the carried tip — the deploy moved the pointer,
    then ``scripts/deploy`` refused and the leg was unjournaled. A
    gated dangling at the deleted branch's tip refuses every fresh cut
    on ``scripts/round``'s real guard (``origin/gated cannot
    fast-forward to the cut SHA``), so the drop moves it back,
    lease-bound, to ``origin/prod``'s tip — and the walk then completes
    through the re-run abandon and the fresh cut."""
    prod = "d" * 40
    _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [_open_record()])
    _seed_round(store, 7, "abandoned")
    calls = _fake_tooling_git(
        checkout,
        monkeypatch,
        heads={"refs/heads/gated": SHA, "refs/heads/prod": prod},
    )
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle["phase"] == "abandon"
    _exit(checkout, 1, _carried_refusal())
    assert rc.poll(ctx, handle) is False
    assert calls == [
        ["ls-remote", "--heads", "origin", "refs/heads/release/r7"],
        ["ls-remote", "--heads", "origin", "refs/heads/gated"],
        ["ls-remote", "--heads", "origin", "refs/heads/prod"],
        [
            "push",
            "-q",
            f"--force-with-lease=refs/heads/release/r7:{SHA}",
            "origin",
            ":refs/heads/release/r7",
        ],
        [
            "push",
            "-q",
            f"--force-with-lease=refs/heads/gated:{SHA}",
            "origin",
            f"{prod}:refs/heads/gated",
        ],
    ]
    assert any("moved back to origin/prod" in t for _k, t in ctx.chunks)

    _exit(checkout, 0, "release/r7 is not on origin — marking the record abandoned\n")
    assert rc.poll(ctx, handle) is False  # swapped onto the cut
    assert checkout["argv"][-1] == [
        str(checkout["root"] / "scripts" / "release"),
        "--cut-only",
    ]
    _exit(checkout, 0, _cut_log("r8"))
    assert rc.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert ctx.stamped["dead_round_abandoned"] == {"n": 7}


def test_drop_release_branch_refuses_a_dangling_gated_without_prod(
    checkout: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gated at the carried tip with ``origin/prod`` unreadable: nothing
    safe to restore the pointer to — the branch stays up and the
    refusal stands for a human."""
    calls = _fake_tooling_git(checkout, monkeypatch, heads={"refs/heads/gated": SHA})
    why, note = rc._drop_release_branch(checkout["root"], "release/r7", SHA)
    assert why and "origin/prod" in why
    assert note == ""
    assert not [c for c in calls if c[0] == "push"]  # nothing deleted


def test_drop_release_branch_reports_a_failed_gated_restore(
    checkout: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The branch delete lands before the gated restore: a restore that
    loses its lease is reported — gated dangles at the deleted tip and
    the message says a human must repair it."""
    prod = "d" * 40
    pushes: list[list[str]] = []

    def fake(root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
        if args[0] == "ls-remote":
            sha = {"refs/heads/gated": SHA, "refs/heads/prod": prod}.get(args[-1], "")
            return subprocess.CompletedProcess(
                args, 0, f"{sha}\t{args[-1]}\n" if sha else "", ""
            )
        if args[0] == "push":
            pushes.append(args)
            rc_ = 1 if args[-1].endswith(":refs/heads/gated") else 0
            return subprocess.CompletedProcess(
                args, rc_, "", "lease lost" if rc_ else ""
            )
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(rc, "_tooling_git", fake)
    why, note = rc._drop_release_branch(checkout["root"], "release/r7", SHA)
    assert why and "origin/gated" in why and "origin/prod" in why
    assert len(pushes) == 2  # the delete landed; the restore refused


# ── release_cut abandons a never-deployed record whose branch is gone ──


def _gone_setup(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record: dict[str, Any] | None = None,
    *,
    gone: bool = True,
) -> tuple[Path, T.PlanMint]:
    script = _round_script(checkout)
    _local_round(tmp_path, monkeypatch, [record or _open_record()])
    seen: list[tuple[Path, str]] = []

    def listing(root: Path, branch: str) -> bool:
        seen.append((root, branch))
        return gone

    monkeypatch.setattr(rc, "_origin_branch_gone", listing)
    checkout["listed"] = seen
    return script, T.mint_release_pass(store)


def test_release_cut_abandons_an_open_record_whose_branch_is_gone(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """r262: the pass was dropped, its origin branch deleted, the clone's
    ``round.json`` kept r7 open (never deployed, no shared-row dispute).
    The cut first runs the detached ``cut --abandon``, then the cut; the
    job records ``meta.preflight`` and the summary says so."""
    script, mint = _gone_setup(store, checkout, tmp_path, monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert ctx.failures == []
    assert handle is not None and handle["phase"] == "abandon_gone"
    assert checkout["listed"] == [(checkout["root"], "release/r7")]
    assert checkout["argv"] == [[str(script), "cut", "--abandon"]]
    assert checkout["env"] == [{"PRECIS_GRIPE_NOTE": "0"}]

    _exit(checkout, 0, "release/r7 is not on origin — marking the record abandoned\n")
    assert rc.poll(ctx, handle) is False  # swapped onto the cut
    assert checkout["argv"][-1] == [
        str(checkout["root"] / "scripts" / "release"),
        "--cut-only",
    ]
    assert ctx.stamped["preflight"] == "abandoned r7"
    assert handle["tooling"] == "abc123def"

    _exit(checkout, 0, _cut_log("r8"))
    assert rc.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert "abandoned r7 (preflight)" in ctx.chunks[-1][1]


def test_release_cut_gone_abandon_failure_cuts_nothing(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _script, mint = _gone_setup(store, checkout, tmp_path, monkeypatch)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None
    _exit(checkout, 1, "scripts/round: cut refused — nope\n")
    assert rc.poll(ctx, handle) is True
    assert "no cut launched" in ctx.failures[0]
    assert "preflight" not in ctx.stamped
    assert len(checkout["argv"]) == 1


@pytest.mark.parametrize(
    "why",
    ["branch_present", "deployment", "deploy", "live_deploy", "no_record", "pending"],
)
def test_release_cut_gone_abandon_is_skipped_unless_every_condition_holds(
    store: Store,
    checkout: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    why: str,
) -> None:
    record = {
        "deployment": _open_record(deployment={"sha": SHA}),
        "deploy": _open_record(deploy={"at": "x"}),
        "pending": _open_record(cut_pending=True),
    }.get(why, _open_record())
    _script, mint = _gone_setup(
        store,
        checkout,
        tmp_path,
        monkeypatch,
        record,
        gone=why != "branch_present",
    )
    if why == "no_record":
        _local_round(tmp_path, monkeypatch, [])
    if why == "live_deploy":
        store.insert_ref(
            kind="job",
            slug=None,
            title="release_deploy job",
            meta={"job_type": "release_deploy"},
            parent_id=mint.ids["deploy"],
        )
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert ctx.failures == []
    assert handle is not None and "phase" not in handle
    assert checkout["argv"] == [
        [str(checkout["root"] / "scripts" / "release"), "--cut-only"]
    ]
    assert "preflight" not in ctx.stamped


def test_origin_branch_gone_needs_a_listing_that_succeeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Absent from a successful listing is gone; a present branch and an
    unreachable origin (a failed listing is not absence) are not."""
    monkeypatch.setattr(
        rc._factory_git, "git_auth_env", lambda base=None: dict(os.environ)
    )
    work = tmp_path / "work"
    work.mkdir()
    _g(work, "init", "-q", "-b", "main")
    (work / "f").write_text("x\n", encoding="utf-8")
    _g(work, "add", "-A")
    _g(work, "commit", "-q", "-m", "m")
    _g(work, "branch", "release/r7")
    origin = tmp_path / "origin.git"
    _g(tmp_path, "clone", "-q", "--bare", str(work), str(origin))
    clone = tmp_path / "clone"
    _g(tmp_path, "clone", "-q", str(origin), str(clone))
    assert rc._origin_branch_gone(clone, "release/r7") is False
    assert rc._origin_branch_gone(clone, "release/r8") is True
    _g(clone, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    assert rc._origin_branch_gone(clone, "release/r8") is False


# ── the cut runs origin/main's release tooling ───────────────────────

_REAL_REFRESH_TOOLING = rc.refresh_tooling


def _g(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


@pytest.fixture
def stale_checkout(
    tmp_path: Path, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """A real clone one commit behind origin/main, whose newer commit
    rewrote ``scripts/round`` and ``scripts/lib``: the real
    :func:`refresh_tooling` runs against it."""
    work = tmp_path / "work"
    work.mkdir()
    _g(work, "init", "-q", "-b", "main")
    (work / "scripts" / "lib").mkdir(parents=True)
    (work / "scripts" / "release").write_text("#!/bin/sh\n# old\n", encoding="utf-8")
    (work / "scripts" / "round").write_text("#!/bin/sh\n# old\n", encoding="utf-8")
    (work / "scripts" / "lib" / "x.py").write_text("OLD = 1\n", encoding="utf-8")
    (work / "other.txt").write_text("keep\n", encoding="utf-8")
    _g(work, "add", "-A")
    _g(work, "commit", "-q", "-m", "old")
    origin = tmp_path / "origin.git"
    _g(tmp_path, "clone", "-q", "--bare", str(work), str(origin))
    root = checkout["root"]
    for child in sorted(root.rglob("*"), reverse=True):
        child.unlink() if child.is_file() else child.rmdir()
    root.rmdir()
    _g(tmp_path, "clone", "-q", str(origin), str(root))
    (work / "scripts" / "round").write_text("#!/bin/sh\n# NEW\n", encoding="utf-8")
    (work / "scripts" / "lib" / "x.py").write_text("NEW = 1\n", encoding="utf-8")
    (work / "other.txt").write_text("moved\n", encoding="utf-8")
    _g(work, "commit", "-q", "-am", "new")
    _g(work, "push", "-q", str(origin), "main")
    checkout["tip"] = _g(work, "rev-parse", "HEAD")
    checkout["origin"] = origin
    checkout["work"] = work
    # The re-clone dropped the fixture's overlay (gr713351); keep it
    # outside the clone so the tooling tests' tree stays clean.
    shared = tmp_path / "overlay"
    _init_overlay(shared / "inventory")
    (shared / ".vault-pass").write_text("x\n", encoding="utf-8")
    monkeypatch.setenv("PRECIS_OVERLAY_DIR", str(shared / "inventory"))
    monkeypatch.setattr(rc, "refresh_tooling", _REAL_REFRESH_TOOLING)
    monkeypatch.setattr(
        rc._factory_git, "git_auth_env", lambda base=None: dict(os.environ)
    )
    return checkout


def test_release_cut_runs_origin_mains_tooling_not_the_trees(
    store: Store, stale_checkout: dict[str, Any]
) -> None:
    """The working tree is behind origin/main: the launched
    ``scripts/release`` sources the fresh ``scripts/round`` and
    ``scripts/lib``. HEAD and unrelated files stay put; the refreshed
    paths read as staged (index == origin/main), not as unstaged edits."""
    root = stale_checkout["root"]
    head_before = _g(root, "rev-parse", "HEAD")
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert ctx.failures == []
    tip9 = stale_checkout["tip"][:9]
    assert handle is not None and handle["tooling"] == tip9
    assert ctx.stamped["tooling"] == tip9
    assert (root / "scripts" / "round").read_text(encoding="utf-8").endswith("# NEW\n")
    assert (root / "scripts" / "lib" / "x.py").read_text(
        encoding="utf-8"
    ) == "NEW = 1\n"
    assert (root / "other.txt").read_text(encoding="utf-8") == "keep\n"
    assert _g(root, "rev-parse", "HEAD") == head_before
    assert _g(root, "diff", "--name-only") == ""  # nothing unstaged
    assert _g(root, "diff", "--cached", "--name-only").splitlines() == [
        "scripts/lib/x.py",
        "scripts/round",
    ]
    _g(root, "merge", "--ff-only", "origin/main")  # the next pull still works

    _exit(stale_checkout, 0, _cut_log())
    assert rc.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert f"- tooling: {tip9}" in ctx.chunks[-1][1]


def test_release_cut_tooling_refresh_is_idempotent(
    store: Store, stale_checkout: dict[str, Any]
) -> None:
    root = stale_checkout["root"]
    label, added = rc.refresh_tooling(root)
    index = _g(root, "write-tree")
    assert rc.refresh_tooling(root) == (label, added)
    assert label == stale_checkout["tip"][:9] and added == []
    assert _g(root, "write-tree") == index


def test_release_cut_tooling_fetch_failure_runs_the_tree_and_says_so(
    store: Store, stale_checkout: dict[str, Any]
) -> None:
    root = stale_checkout["root"]
    _g(root, "remote", "set-url", "origin", str(root.parent / "gone.git"))
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert ctx.failures == []
    assert handle is not None
    assert handle["tooling"].startswith("working tree (fetch of origin/main failed")
    assert (root / "scripts" / "round").read_text(encoding="utf-8").endswith("# old\n")
    assert len(stale_checkout["argv"]) == 1  # the cut still launched
    _exit(stale_checkout, 0, _cut_log())
    assert rc.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert "- tooling: working tree (fetch of origin/main failed" in ctx.chunks[-1][1]


def test_release_cut_tooling_never_overwrites_local_edits(
    store: Store, stale_checkout: dict[str, Any]
) -> None:
    root = stale_checkout["root"]
    (root / "scripts" / "round").write_text(
        "#!/bin/sh\n# hand edit\n", encoding="utf-8"
    )
    label, added = rc.refresh_tooling(root)
    assert label == "working tree (tooling paths carry local edits; not refreshed)"
    assert added is None
    assert (
        (root / "scripts" / "round").read_text(encoding="utf-8").endswith("hand edit\n")
    )


def test_the_refresh_mirrors_what_main_deleted(
    store: Store, stale_checkout: dict[str, Any]
) -> None:
    """gr620480: the refresh is a mirror, not an overlay — a lib file main
    deleted goes too; the restore drops the files the refresh added and
    leaves the checkout exactly at HEAD."""
    root = stale_checkout["root"]
    work = stale_checkout["work"]
    _g(work, "rm", "-q", "scripts/lib/x.py")
    (work / "scripts" / "lib").mkdir(parents=True, exist_ok=True)
    (work / "scripts" / "lib" / "y.py").write_text("NEW = 2\n", encoding="utf-8")
    _g(work, "add", "-A")
    _g(work, "commit", "-q", "-m", "swap")
    _g(work, "push", "-q", str(stale_checkout["origin"]), "main")
    tip = _g(work, "rev-parse", "HEAD")
    label, added = rc.refresh_tooling(root)
    assert label == tip[:9] and added == ["scripts/lib/y.py"]
    assert not (root / "scripts" / "lib" / "x.py").exists()
    assert (root / "scripts" / "lib" / "y.py").read_text(
        encoding="utf-8"
    ) == "NEW = 2\n"
    rc.restore_tooling(root, added)
    assert _g(root, "status", "--porcelain") == ""
    assert (root / "scripts" / "lib" / "x.py").read_text(
        encoding="utf-8"
    ) == "OLD = 1\n"
    assert not (root / "scripts" / "lib" / "y.py").exists()


def test_the_tooling_refresh_is_undone_when_the_run_ends(
    store: Store, stale_checkout: dict[str, Any]
) -> None:
    """gr620480: the staged tooling state must not outlive the launch —
    the finished run puts the paths back at HEAD, and a main that moved
    them again still fast-forwards (no ``merge --ff-only`` refusal on the
    leftovers)."""
    root = stale_checkout["root"]
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and handle["tooling_added"] == []
    _exit(stale_checkout, 0, _cut_log())
    assert rc.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert _g(root, "status", "--porcelain") == ""
    assert (root / "scripts" / "round").read_text(encoding="utf-8").endswith("# old\n")
    work = stale_checkout["work"]
    (work / "scripts" / "round").write_text("#!/bin/sh\n# NEWER\n", encoding="utf-8")
    _g(work, "commit", "-q", "-am", "newer")
    _g(work, "push", "-q", str(stale_checkout["origin"]), "main")
    _g(root, "fetch", "-q", "origin", "main")
    _g(root, "merge", "--ff-only", "origin/main")  # not refused on leftovers


def test_a_failed_launch_restores_the_tooling(
    store: Store, stale_checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launch that never starts never gets polled: the undo happens at
    once."""
    root = stale_checkout["root"]
    mint = T.mint_release_pass(store)

    def boom(argv: list[str], **kw: Any) -> int:
        raise OSError("exec failed")

    monkeypatch.setattr(rc, "_launch", boom)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    assert rc.submit(ctx, None) is None
    assert ctx.failures
    assert _g(root, "status", "--porcelain") == ""


@pytest.mark.parametrize("permission_denied", [False, True])
def test_a_kill_restores_the_tooling(
    store: Store,
    stale_checkout: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    permission_denied: bool,
) -> None:
    """A wall-clock kill restores the paths too — a run that never gets
    polled again must not leave its staging behind."""
    root = stale_checkout["root"]
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None
    assert _g(root, "diff", "--cached", "--name-only") != ""
    signals: list[tuple[int, int]] = []
    if permission_denied:
        import os

        def denied(pgid: int, sig: int) -> None:
            signals.append((pgid, int(sig)))
            raise PermissionError("foreign process group")

        monkeypatch.setattr(os, "killpg", denied)
    rc.kill(ctx, handle)
    if permission_denied:
        assert signals == [(handle["pgid"], 15)]
        assert f"permission denied for pgid {handle['pgid']}" in caplog.text
    assert _g(root, "status", "--porcelain") == ""
    assert (root / "scripts" / "round").read_text(encoding="utf-8").endswith("# old\n")


def test_the_restore_keeps_added_paths_head_now_tracks(
    store: Store, stale_checkout: dict[str, Any]
) -> None:
    """The HEAD at restore time can differ from the HEAD the refresh
    saw — here the staged state was committed, advancing HEAD onto one
    of the added paths. Dropping the whole saved ``added`` list stages
    the deletion of a file HEAD now legitimately tracks; the restore
    deletes only what the current HEAD still does not."""
    root = stale_checkout["root"]
    work = stale_checkout["work"]
    for name in ("y.py", "z.py"):
        (work / "scripts" / "lib" / name).write_text(
            f"NEW = '{name}'\n", encoding="utf-8"
        )
    _g(work, "add", "-A")
    _g(work, "commit", "-q", "-m", "add lib files")
    _g(work, "push", "-q", str(stale_checkout["origin"]), "main")
    _label, added = rc.refresh_tooling(root)
    assert added == ["scripts/lib/y.py", "scripts/lib/z.py"]
    # HEAD advances over the staging, but only onto y.py.
    _g(root, "commit", "-q", "-m", "take y.py", "--", "scripts/lib/y.py")
    rc.restore_tooling(root, added)
    assert _g(root, "status", "--porcelain") == ""
    assert _g(root, "ls-files", "--error-unmatch", "--", "scripts/lib/y.py") == (
        "scripts/lib/y.py"
    )
    assert (root / "scripts" / "lib" / "y.py").read_text(
        encoding="utf-8"
    ) == "NEW = 'y.py'\n"
    assert not (root / "scripts" / "lib" / "z.py").exists()


def test_a_refresh_error_after_checkout_keeps_the_cleanup_owed(
    store: Store, stale_checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception after the checkout applied (the dropped-paths diff
    timing out) must not answer ``added=None`` — that strands the staged
    tooling. The handler undoes the partial apply itself; when even the
    undo fails, the returned ``added`` keeps the obligation for the
    end-of-run restore."""
    root = stale_checkout["root"]
    work = stale_checkout["work"]
    (work / "scripts" / "lib" / "y.py").write_text("NEW = 2\n", encoding="utf-8")
    _g(work, "add", "-A")
    _g(work, "commit", "-q", "-m", "add lib file")
    _g(work, "push", "-q", str(stale_checkout["origin"]), "main")

    real = rc._tooling_paths_diff

    def flaky(root_: Path, filt: str, sha: str) -> list[str]:
        if filt == "D":
            raise subprocess.TimeoutExpired(["git"], 120)
        return real(root_, filt, sha)

    monkeypatch.setattr(rc, "_tooling_paths_diff", flaky)
    label, added = rc.refresh_tooling(root)
    assert added is None and label.startswith("working tree (TimeoutExpired")
    assert _g(root, "status", "--porcelain") == ""
    assert not (root / "scripts" / "lib" / "y.py").exists()

    # The undo itself fails: the obligation survives in the answer.
    def wedged(root_: Path, _files: list[str]) -> None:
        raise OSError("index locked")

    monkeypatch.setattr(rc, "restore_tooling", wedged)
    label, added = rc.refresh_tooling(root)
    assert label.startswith("working tree (TimeoutExpired")
    assert added == ["scripts/lib/y.py"]
    assert "A  scripts/lib/y.py" in _g(root, "status", "--porcelain")


# ── the deploy is pinned to the cut's host and checkout ──────────────


def test_deploy_dispatch_needs_the_cut_host(store: Store) -> None:
    mint = _cut(store, host="node-a", checkout="/srv/repo")
    _comment(store, mint.ids["approval"], "answer: deploy r7")
    todo = mint.ids["deploy"]
    for params in ({"todo_id": todo}, {"todo_id": todo, "target_node": "node-b"}):
        refusal = rd.validate_submit(store, params=params)
        assert refusal is not None and "'node-a'" in refusal, refusal
        assert "target_node='node-a'" in refusal
    assert (
        rd.validate_submit(store, params={"todo_id": todo, "target_node": "node-a"})
        is None
    )


def test_deploy_run_refuses_another_host_or_checkout(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = str(checkout["root"])
    mint = _cut(store, host="node-a", checkout=root)
    _comment(store, mint.ids["approval"], "answer: deploy r7")
    params = {"todo_id": mint.ids["deploy"], "target_node": "node-a"}

    # Wrong node, then no node at all: refused with the recorded host named.
    for env in ("node-b", None):
        if env is None:
            monkeypatch.delenv("PRECIS_NODE", raising=False)
        else:
            monkeypatch.setenv("PRECIS_NODE", env)
        ctx = Ctx(store, dict(params))
        assert rd.submit(ctx, None) is None
        assert "'node-a'" in ctx.failures[0], ctx.failures
    assert checkout["argv"] == []

    # Right node, other checkout: refused naming the recorded checkout.
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    monkeypatch.setattr(rs, "slice_root", lambda: Path("/elsewhere/repo"))
    ctx = Ctx(store, dict(params))
    assert rd.submit(ctx, None) is None
    assert repr(root) in ctx.failures[0], ctx.failures
    assert checkout["argv"] == []

    # Same node, same checkout: launches.
    monkeypatch.setattr(rs, "slice_root", lambda: checkout["root"])
    ctx = Ctx(store, dict(params))
    assert rd.submit(ctx, None) is not None, ctx.failures
    assert len(checkout["argv"]) == 1


def test_pin_refusal_without_a_recorded_pin_allows_anything() -> None:
    assert R.pin_refusal(None, host=None) is None
    assert R.pin_refusal({"rN": "r7"}, host=None, checkout="/x") is None
    rel = {"rN": "r7", "host": "node-a", "checkout": "/srv/repo"}
    assert R.pin_refusal(rel, host="node-a", checkout="/srv/repo") is None
    assert R.pin_refusal(rel, host="node-a") is None  # dispatch: no checkout yet


# ── the plan tick drives the plan ───────────────────────────────────


def _only_job(store: Store, todo_id: int) -> tuple[int, dict[str, Any]]:
    jobs = _jobs_under(store, todo_id)
    assert len(jobs) == 1, jobs
    return jobs[0]


@pytest.mark.parametrize("host", [None, "node-a"])
def test_tick_walks_a_release_pass_to_the_deploy(
    store: Store, host: str | None
) -> None:
    mint = T.mint_release_pass(store)
    ids = mint.ids
    res = pd.run_pass(store)
    assert res.dispatched == 1
    job, meta = _only_job(store, ids["cut"])
    assert (meta["job_type"], meta["executor"]) == ("release_cut", "ssh_node")
    # The first cut has no meta.release.host: pinned to release.cut_host.
    assert meta["params"] == {"todo_id": ids["cut"], "target_node": "node-a"}

    # The cut job: record the cut, succeed. The tick closes the cut and
    # dispatches the poll on job_inproc in the same pass.
    R.record_cut(
        store,
        ids["cut"],
        "r7",
        SHA,
        RNG,
        repo="o/r",
        host=host,
        checkout="/srv/repo" if host else None,
    )
    _succeed(store, job)
    pd.run_pass(store)
    assert _status(store, ids["cut"]) == "done"
    job, meta = _only_job(store, ids["poll"])
    assert (meta["job_type"], meta["executor"]) == ("ci_verdict_poll", "job_inproc")
    assert meta["params"] == {"todo_id": ids["poll"]}
    assert pd.run_pass(store).dispatched == 0  # one poll at a time

    # The poll records green and succeeds: poll closes, then gate opens, the
    # loop closes empty and the approval waits for an answer.
    R.record_ci_verdict(store, SHA, RNG, "green", "31")
    _succeed(store, job)
    pd.run_pass(store)
    res = pd.run_pass(store)
    assert _status(store, ids["gate"]) == "done"
    assert _status(store, ids["loop"]) == "done"
    assert _jobs_under(store, ids["loop"]) == []
    assert _status(store, ids["approval"]) == "open"
    assert _jobs_under(store, ids["deploy"]) == []

    # 'hold' opens the answer gate, but the deploy is never dispatched.
    _comment(store, ids["approval"], "answer: hold")
    res = pd.run_pass(store)
    assert _status(store, ids["approval"]) == "done"
    assert _jobs_under(store, ids["deploy"]) == []
    assert any("not approved" in n for n in res.notes), res.notes

    # 'deploy r7' dispatches release_deploy.
    _comment(store, ids["approval"], "answer: deploy r7")
    pd.run_pass(store)
    _job, meta = _only_job(store, ids["deploy"])
    assert (meta["job_type"], meta["executor"]) == ("release_deploy", "ssh_node")
    # The tick pins the deploy to the node the cut ran on.
    want = {"todo_id": ids["deploy"], **({"target_node": host} if host else {})}
    assert meta["params"] == want


# ── a red verdict re-cuts (td543855) ────────────────────────────────

SHA2 = "beef" + "2" * 36
RNG2 = f"{PREV}..{SHA2[:12]}"


def _close(store: Store, todo_id: int) -> None:
    store.add_tag(
        todo_id, Tag.closed("STATUS", "done"), set_by="system", replace_prefix=True
    )


def _iteration(store: Store, loop_id: int) -> dict[str, int]:
    """The loop's children keyed by their release-fix role."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, meta FROM refs WHERE kind = 'todo' AND parent_id = %s "
            "AND retired_at IS NULL ORDER BY ref_id",
            (loop_id,),
        ).fetchall()
    keys = {
        "ci_red_digest": "digest",
        "run_slice": "fix",
        "ci_verdict_poll": "poll",
    }
    out: dict[str, int] = {}
    for ref_id, meta in rows:
        op = meta["op"]
        key = "restamp" if isinstance(op, dict) else keys[op]
        assert key not in out, (key, rows)
        out[key] = int(ref_id)
    return out


SHA3 = "cafe" + "3" * 36
RNG3 = f"{PREV}..{SHA3[:12]}"


def _red_iteration(store: Store) -> tuple[T.PlanMint, dict[str, int]]:
    """A cut r7 that went red on run 31, iteration 1 minted."""
    mint = T.mint_release_pass(store)
    ids = mint.ids
    pd.run_pass(store)
    job, _ = _only_job(store, ids["cut"])
    R.record_cut(store, ids["cut"], "r7", SHA, RNG, repo="o/r")
    _succeed(store, job)
    pd.run_pass(store)
    job, _ = _only_job(store, ids["poll"])
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    _succeed(store, job)
    pd.run_pass(store)
    res = pd.run_pass(store)
    assert res.loops_minted == 1, res.notes
    return mint, _iteration(store, ids["loop"])


def _two_fixes_land_and_restamp(
    store: Store, mint: T.PlanMint, it: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The digest splits the red in two, both fixes land on release/r7
    (closed), and the restamp node moves meta.release onto the head."""
    extra = T.mint_release_fix_clusters(
        store, it["digest"], it["fix"], ["tests/test_beta.py"]
    )
    pd.run_pass(store)
    job, _ = _only_job(store, it["digest"])
    _succeed(store, job)
    _close(store, it["digest"])
    for fix_id in (it["fix"], *extra):
        _close(store, fix_id)
    assert _jobs_under(store, it["poll"]) == []  # blocked by the restamp
    pd.run_pass(store)
    job, meta = _only_job(store, it["restamp"])
    assert (meta["job_type"], meta["executor"]) == ("ci_verdict_poll", "job_inproc")
    assert meta["params"] == {"restamp": True, "todo_id": it["restamp"]}
    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: SHA3)
    ctx = Ctx(store, meta["params"])
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    rel = _meta(store, mint.root_id)["release"]
    assert (rel["rN"], rel["sha"], rel["range"]) == ("r7", SHA3, RNG3)
    assert (rel["cut_sha"], rel["cut_range"]) == (SHA, RNG)
    want = {"kind": "tests-green", "args": {"range": RNG3}}
    assert _meta(store, mint.ids["gate"])["gate"] == want
    assert _meta(store, mint.ids["loop"])["loop"]["until"] == want
    _succeed(store, job)
    pd.run_pass(store)


def test_red_cut_fixed_on_the_release_branch_deploys_its_restamped_head(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """release-train T1 review: red cut -> two fixes land on release/r7 ->
    the restamp moves meta.release onto the head -> the poll reads the
    head's run (the fixes' push), green -> the loop closes and the
    approval for r7 opens. No re-cut, no iteration 2."""
    mint, it = _red_iteration(store)
    ids = mint.ids
    assert set(it) == {"digest", "fix", "restamp", "poll"}
    fix = _meta(store, it["fix"])
    assert (fix["op"], fix["land_target"]) == ("run_slice", "release/r7")
    _two_fixes_land_and_restamp(store, mint, it, monkeypatch)

    job, meta = _only_job(store, it["poll"])
    assert meta["params"] == {"todo_id": it["poll"]}
    target = cvp.resolve_target(store, meta["params"])
    assert (target["sha"], target["range"], target["branch"]) == (
        SHA3,
        RNG3,
        "release/r7",
    )
    R.record_ci_verdict(store, SHA3, RNG3, "green", "41")
    _succeed(store, job)
    pd.run_pass(store)
    res = pd.run_pass(store)
    assert res.loops_minted == 0, res.notes
    assert _status(store, ids["gate"]) == "done"
    assert _status(store, ids["loop"]) == "done"
    assert _meta(store, ids["loop"])["loop"]["count"] == 1
    assert _status(store, ids["approval"]) == "open"
    assert _meta(store, ids["approval"])["ask"]["options"] == ["deploy r7", "hold"]
    assert not any(
        m.get("job_type") == "release_cut"
        for key in it.values()
        for _j, m in _jobs_under(store, key)
    )


@pytest.mark.parametrize("mode", ["clusters", "owner"])
def test_a_second_red_on_the_restamped_head_digests_the_heads_run(
    store: Store, monkeypatch: pytest.MonkeyPatch, checkout: dict[str, Any], mode: str
) -> None:
    """The head the fixes produced goes red too: iteration 2's digest reads
    the head's run 41 and copies the standing brief into every fixer."""
    mint, it = _red_iteration(store)
    rs._append_comment(store, mint.root_id, "brief: Carry the corrective from main.")
    rs._append_comment(
        store, it["fix"], "handoff: The fixture expires at midnight UTC."
    )
    rs._append_comment(store, mint.ids["loop"], "brief: Obsolete guidance.")
    rs._append_comment(store, mint.ids["loop"], "brief: Apply it only in your scope.")
    _two_fixes_land_and_restamp(store, mint, it, monkeypatch)
    job, _ = _only_job(store, it["poll"])
    R.record_ci_verdict(store, SHA3, RNG3, "red", "41")
    _succeed(store, job)
    pd.run_pass(store)
    res = pd.run_pass(store)
    assert res.loops_minted == 1, res.notes
    it2 = {
        k: v for k, v in _iteration2(store, mint.ids["loop"], set(it.values())).items()
    }
    script = _ci_failed_script(checkout)
    ctx = Ctx(store, {"todo_id": it2["digest"]})
    handle = crd.submit(ctx, None)
    assert ctx.failures == []
    assert checkout["argv"][-1] == [str(script), "41"]
    psettings.set_setting("release.fix_mode", mode, store=store)
    _exit(checkout, 0, _THREE_CLUSTER_RED)
    assert crd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    fixers = set(_fixes(store, mint)) - {it["fix"]}
    active = [fix for fix in fixers if _status(store, fix) != "done"]
    assert len(active) == (3 if mode == "clusters" else 1)
    for fix in active:
        brief = _todo_comments(store, fix)[0]
        assert brief.startswith("brief: release r7")
        assert "Obsolete guidance" not in brief
        assert f"td{it['fix']}: handoff: The fixture expires at midnight UTC." in brief
        assert "steer: followed" in brief
        assert (
            brief.index("Standing brief from the release owner")
            < brief.index("Carry the corrective from main.")
            < brief.index("Apply it only in your scope.")
            < brief.index("== test-linux")
        )


def test_restamp_reports_current_fixer_steer(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, it = _red_iteration(store)
    fix = it["fix"]
    rs._append_comment(store, fix, "handoff: steer: followed")
    rs._append_comment(store, fix, "brief: release owner guidance\nsteer: followed")
    rs._append_comment(
        store,
        fix,
        "handoff: no-op: already fixed\nsteer: not followed because main lacks the fix",
    )
    _close(store, fix)
    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: SHA)
    ctx = Ctx(store, {"restamp": True, "todo_id": it["restamp"]})
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert [line for _, line in ctx.chunks if line.startswith(f"td{fix} steer:")] == [
        f"td{fix} steer: not followed because main lacks the fix"
    ]


# ── gr741486: the release head moves after the loop closed ───────────


def _green_cut(store: Store) -> T.PlanMint:
    """A cut r7 whose first verdict is green: the gate is open and the
    fix loop closed with no iteration — the deploy is next."""
    mint = T.mint_release_pass(store)
    ids = mint.ids
    pd.run_pass(store)
    job, _ = _only_job(store, ids["cut"])
    R.record_cut(store, ids["cut"], "r7", SHA, RNG, repo="o/r")
    _succeed(store, job)
    pd.run_pass(store)
    job, _ = _only_job(store, ids["poll"])
    R.record_ci_verdict(store, SHA, RNG, "green", "31")
    _succeed(store, job)
    pd.run_pass(store)
    pd.run_pass(store)
    assert (_status(store, ids["gate"]), _status(store, ids["loop"])) == (
        "done",
        "done",
    )
    return mint


def _loop_ops(store: Store, loop_id: int, skip: tuple[int, ...] = ()) -> list[str]:
    """The op of each of the loop's children outside ``skip``, id order;
    a restamp reads ``restamp``."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, meta FROM refs WHERE kind = 'todo' AND parent_id = %s "
            "AND retired_at IS NULL ORDER BY ref_id",
            (loop_id,),
        ).fetchall()
    return [
        "restamp" if isinstance(meta["op"], dict) else str(meta["op"])
        for ref_id, meta in rows
        if int(ref_id) not in skip
    ]


def _carried(store: Store, mint: T.PlanMint, monkeypatch: pytest.MonkeyPatch) -> int:
    """A corrective is pushed to release/r7 (head SHA3) after the green
    verdict and the poll's open-pass tick follows it; returns the poll
    it minted under the loop."""
    monkeypatch.setattr(rpoll, "release_head", lambda store, rel: SHA3)
    note = rpoll.follow_moved_head(store, mint.root_id)
    assert note is not None and f"{SHA[:9]} -> {SHA3[:9]}" in note
    (poll,) = _children_of(store, mint.ids["loop"])
    return poll


def _children_of(store: Store, parent: int) -> list[int]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id FROM refs WHERE kind = 'todo' AND parent_id = %s "
            "AND retired_at IS NULL ORDER BY ref_id",
            (parent,),
        ).fetchall()
    return [int(r[0]) for r in rows]


def test_a_head_moved_after_the_green_verdict_is_restamped_and_polled(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """r341: a corrective was carried onto the branch after poll#2's
    green and the deploy was dispatched 18 s later on the old head's
    verdict. The pass now moves onto the new head, reopens the gate and
    the loop and polls; green there closes both again and counts no fix
    iteration. If this fails the plan deploys on a verdict for a head
    the release no longer has."""
    mint = _green_cut(store)
    ids = mint.ids
    poll = _carried(store, mint, monkeypatch)
    rel = _meta(store, mint.root_id)["release"]
    assert (rel["sha"], rel["range"]) == (SHA3, RNG3)
    assert (rel["cut_sha"], rel["cut_range"]) == (SHA, RNG)
    want = {"kind": "tests-green", "args": {"range": RNG3}}
    assert _meta(store, ids["gate"])["gate"] == want
    assert _meta(store, ids["loop"])["loop"]["until"] == want
    assert (_status(store, ids["gate"]), _status(store, ids["loop"])) == (
        "open",
        "open",
    )
    assert _loop_ops(store, ids["loop"]) == ["ci_verdict_poll"]
    # The head is the recorded one now: a second tick writes nothing.
    assert rpoll.follow_moved_head(store, mint.root_id) is None
    assert _children_of(store, ids["loop"]) == [poll]

    pd.run_pass(store)
    job, meta = _only_job(store, poll)
    target = cvp.resolve_target(store, meta["params"])
    assert (target["sha"], target["range"]) == (SHA3, RNG3)
    assert _status(store, ids["loop"]) == "open"  # waits for its poll
    R.record_ci_verdict(store, SHA3, RNG3, "green", "41")
    _succeed(store, job)
    pd.run_pass(store)
    res = pd.run_pass(store)
    assert res.loops_minted == 0, res.notes
    assert (_status(store, ids["gate"]), _status(store, ids["loop"])) == (
        "done",
        "done",
    )
    assert not _meta(store, ids["loop"])["loop"].get("count")


def test_a_red_on_the_moved_head_mints_a_fix_iteration(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The carried corrective breaks the branch: the loop the follow
    reopened mints release-fix iteration 1 on the new head's red run. If
    this fails that red has no fix nodes and the pass waits on a hand."""
    mint = _green_cut(store)
    ids = mint.ids
    poll = _carried(store, mint, monkeypatch)
    pd.run_pass(store)
    job, _ = _only_job(store, poll)
    R.record_ci_verdict(store, SHA3, RNG3, "red", "41")
    _succeed(store, job)
    pd.run_pass(store)
    res = pd.run_pass(store)
    assert res.loops_minted == 1, res.notes
    assert _meta(store, ids["loop"])["loop"]["count"] == 1
    assert _loop_ops(store, ids["loop"], (poll,)) == [
        "ci_red_digest",
        "run_slice",
        "restamp",
        "ci_verdict_poll",
    ]
    assert _status(store, ids["gate"]) == "open"


def test_the_head_follow_leaves_an_iteration_in_flight_alone(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poll or restamp still open under the open loop reads the live
    head itself; a second poll would only race it."""
    mint, it = _red_iteration(store)
    before = _children_of(store, mint.ids["loop"])
    monkeypatch.setattr(rpoll, "release_head", lambda store, rel: SHA3)
    assert rpoll.follow_moved_head(store, mint.root_id) is None
    assert _children_of(store, mint.ids["loop"]) == before
    assert _meta(store, mint.root_id)["release"]["sha"] == SHA


@pytest.mark.parametrize("case", ["same", "unreadable", "started", "dry-run"])
def test_the_head_follow_writes_nothing_without_a_moved_head_it_may_follow(
    store: Store, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    mint = _green_cut(store)
    ids = mint.ids
    head = {"same": SHA, "unreadable": None}.get(case, SHA3)
    monkeypatch.setattr(rpoll, "release_head", lambda store, rel: head)
    if case == "started":
        R.mark_deploy_started(store, ids["deploy"])
    note = rpoll.follow_moved_head(store, mint.root_id, dry_run=case == "dry-run")
    if case == "dry-run":
        assert note is not None and "would restamp and poll" in note
    else:
        assert note is None
    assert _children_of(store, ids["loop"]) == []
    assert _status(store, ids["loop"]) == "done"
    assert _meta(store, mint.root_id)["release"]["sha"] == SHA


@pytest.mark.parametrize("status", ["won't-do", "cancelled"])
def test_the_head_follow_leaves_a_loop_someone_closed_by_hand(
    store: Store, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """Whoever closed the fix loop won't-do or cancelled took the fixing
    over: their push is not followed, so a red on it cannot start
    fixers again, and the note says why the deploy stays refused."""
    mint = _green_cut(store)
    ids = mint.ids
    store.add_tag(
        ids["loop"], Tag.closed("STATUS", status), set_by="agent", replace_prefix=True
    )
    monkeypatch.setattr(rpoll, "release_head", lambda store, rel: SHA3)
    note = rpoll.follow_moved_head(store, mint.root_id)
    assert note is not None and f"was closed {status}" in note
    assert _children_of(store, ids["loop"]) == []
    assert _status(store, ids["loop"]) == status
    assert _meta(store, mint.root_id)["release"]["sha"] == SHA


def test_the_head_follow_yields_to_a_deploy_that_launched_meanwhile(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deploy stamps its start between the follow's first read and
    its lock: the follow re-reads under the lock and restamps nothing.
    If this fails a running deploy has its recorded sha, gate and loop
    moved under it."""
    mint = _green_cut(store)
    ids = mint.ids

    def head(store: Store, rel: dict[str, Any]) -> str:
        R.mark_deploy_started(store, ids["deploy"])  # lands after the pre-check
        return SHA3

    monkeypatch.setattr(rpoll, "release_head", head)
    assert rpoll.follow_moved_head(store, mint.root_id) is None
    rel = _meta(store, mint.root_id)["release"]
    assert rel["sha"] == SHA and rel["deploy_started_at"]
    assert _children_of(store, ids["loop"]) == []
    assert (_status(store, ids["gate"]), _status(store, ids["loop"])) == (
        "done",
        "done",
    )


def test_the_head_follow_yields_to_a_restamp_that_landed_meanwhile(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another tick restamped the plan while this one read the head: the
    recorded sha is no longer the one this tick compared, so it writes
    nothing — no second poll."""
    mint = _green_cut(store)
    ids = mint.ids

    def head(store: Store, rel: dict[str, Any]) -> str:
        R.record_head(store, mint.root_id, SHA3)
        return SHA3

    monkeypatch.setattr(rpoll, "release_head", head)
    assert rpoll.follow_moved_head(store, mint.root_id) is None
    assert _children_of(store, ids["loop"]) == []
    assert _status(store, ids["loop"]) == "done"


def test_the_deploy_start_stamp_keeps_a_restamp_written_before_it(
    store: Store,
) -> None:
    """Both writers rewrite the whole ``meta.release`` key; the stamp
    reads the record under the root's row lock, so it lands on top of a
    restamp instead of putting the old sha back."""
    mint = _green_cut(store)
    R.record_head(store, mint.root_id, SHA3)
    R.mark_deploy_started(store, mint.ids["deploy"])
    rel = _meta(store, mint.root_id)["release"]
    assert (rel["sha"], rel["cut_sha"]) == (SHA3, SHA)
    assert rel["deploy_started_at"]
    assert "cleared" in R.clear_deploy_started(store, mint.ids["deploy"])
    rel = _meta(store, mint.root_id)["release"]
    assert rel["sha"] == SHA3 and "deploy_started_at" not in rel


def test_the_open_pass_tick_follows_the_head(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``release_poll.run_pass`` runs the follow for the pass that blocks
    the next cut, and a raise there never ends the tick."""
    mint = _green_cut(store)
    monkeypatch.setattr(rpoll, "_mint_reviewers_only", lambda *a, **k: None)
    seen: list[tuple[int, bool]] = []

    def follow(store: Store, root_id: int, *, dry_run: bool = False) -> str:
        seen.append((root_id, dry_run))
        return "release head: followed"

    monkeypatch.setattr(rpoll, "follow_moved_head", follow)
    noon = datetime(2026, 11, 16, 12, tzinfo=UTC)  # outside every window
    res = rpoll.run_pass(store, repo="o/r", now=noon)
    assert seen == [(mint.root_id, False)]
    assert "release head: followed" in res.notes
    assert res.blocker == f"release-pass td{mint.root_id} is open"

    def boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("github down")

    monkeypatch.setattr(rpoll, "follow_moved_head", boom)
    res = rpoll.run_pass(store, repo="o/r", now=noon)
    assert "release head follow raised — next tick retries" in res.notes
    assert res.blocker == f"release-pass td{mint.root_id} is open"


def test_restamp_parks_on_a_hand_closed_fix_while_the_head_has_not_moved(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr664485 (r309): the fix node closed by hand — a bare ``done``,
    gr663909's hand close — while ``scripts/ship --onto`` was still
    pushing. An unmoved head is then not "no fix landed": the restamp
    parks and re-reads the head, refuses loudly once the park cap is
    spent, and moves ``meta.release`` onto the push when it arrives —
    never leaving the recorded sha on the red cut for the poll to
    judge."""
    mint, it = _red_iteration(store)
    _close(store, it["digest"])
    _close(store, it["fix"])  # a hand close: STATUS:done, no outcome comment
    parks: list[Any] = []

    def _park(*a: Any) -> bool:
        parks.append(a)
        return True

    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: SHA)
    ctx = Ctx(
        store,
        {"restamp": True, "todo_id": it["restamp"]},
        defer=_park,
    )
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert len(parks) == 1
    assert "push may still be in flight" in ctx.chunks[-1][1]
    assert _meta(store, mint.root_id)["release"]["sha"] == SHA

    # The park cap spends and the push never arrived: a loud refusal,
    # not a quiet "no fix landed".
    ctx = Ctx(
        store,
        {"restamp": True, "todo_id": it["restamp"]},
        defer=lambda *a: False,
    )
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures and "cannot move meta.release" in ctx.failures[-1]

    # The push lands: the re-dispatched restamp moves meta.release.
    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: SHA3)
    ctx = Ctx(store, {"restamp": True, "todo_id": it["restamp"]})
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    rel = _meta(store, mint.root_id)["release"]
    assert (rel["sha"], rel["cut_sha"]) == (SHA3, SHA)


def test_restamp_parks_on_a_recorded_land_the_head_does_not_show(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fix node whose ``landed: <sha>`` comment records a push owes
    the release branch that push: a head still on the recorded cut
    means it has not arrived — the restamp waits for it, it does not
    stand down."""
    mint, it = _red_iteration(store)
    _close(store, it["digest"])
    _comment(store, it["fix"], f"landed: {SHA3[:9]} — fix test_alpha")
    _close(store, it["fix"])
    parks: list[Any] = []

    def _park(*a: Any) -> bool:
        parks.append(a)
        return True

    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: SHA)
    ctx = Ctx(
        store,
        {"restamp": True, "todo_id": it["restamp"]},
        defer=_park,
    )
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert len(parks) == 1
    assert f"td{it['fix']} recorded landed: {SHA3[:9]}" in ctx.chunks[-1][1]
    assert _meta(store, mint.root_id)["release"]["sha"] == SHA


def test_restamp_unmoved_head_still_stands_down_on_a_no_land_close(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The "no fix landed" stand-down survives for the closes that
    prove no push is owed — a verdict comment (``no-op:`` — the
    digest's own closes), ``landed: nothing``, ``won't-do``. An
    unmoved head on those writes nothing, as before."""
    mint, it = _red_iteration(store)
    _close(store, it["digest"])
    _comment(store, it["fix"], "no-op: already green on origin/release/r7")
    _close(store, it["fix"])
    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: SHA)
    ctx = Ctx(
        store,
        {"restamp": True, "todo_id": it["restamp"]},
        defer=lambda *a: (_ for _ in ()).throw(AssertionError("parked")),
    )
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert "no fix landed" in ctx.chunks[-1][1]
    assert _meta(store, mint.root_id)["release"]["sha"] == SHA
    assert ctx.stamped["ci_verdict_restamp"] == {"head": SHA, "moved": False}


def test_restamp_stands_down_on_a_handoff_first_line_verdict(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr664485 review: run_slice's finishing contract puts the close
    verdict on the handoff's FIRST line (``handoff: no-op: …``,
    ``handoff: verified: …``); the owed scan must read it there, not
    only on the handoff's later lines — a fix closed with one owes the
    branch nothing, so an unmoved head still stands down."""
    mint, it = _red_iteration(store)
    _close(store, it["digest"])
    _comment(
        store,
        it["fix"],
        "handoff: verified: td987 green on origin/main\n"
        "the loop's next cut is the check",
    )
    _close(store, it["fix"])
    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: SHA)
    ctx = Ctx(
        store,
        {"restamp": True, "todo_id": it["restamp"]},
        defer=lambda *a: (_ for _ in ()).throw(AssertionError("parked")),
    )
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert "no fix landed" in ctx.chunks[-1][1]
    assert _meta(store, mint.root_id)["release"]["sha"] == SHA


def test_restamp_reads_a_land_on_the_handoff_first_line(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first-line read cuts the other way too: ``handoff: landed:
    <sha>`` records a push the unmoved head does not show — the restamp
    waits on it."""
    mint, it = _red_iteration(store)
    _close(store, it["digest"])
    _comment(store, it["fix"], f"handoff: landed: {SHA3[:9]} — fix test_alpha")
    _close(store, it["fix"])
    parks: list[Any] = []

    def _park(*a: Any) -> bool:
        parks.append(a)
        return True

    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: SHA)
    ctx = Ctx(
        store,
        {"restamp": True, "todo_id": it["restamp"]},
        defer=_park,
    )
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert len(parks) == 1
    assert f"td{it['fix']} recorded landed: {SHA3[:9]}" in ctx.chunks[-1][1]
    assert _meta(store, mint.root_id)["release"]["sha"] == SHA


def test_restamp_parks_when_only_an_earlier_attempt_recorded_no_land(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr664485 review: the fix was reopened and its SECOND attempt
    closed bare ``done`` while ``ship --onto`` was still pushing —
    attempt one's ``handoff: no-op:`` is not this attempt's outcome.
    The owed scan stops at the previous attempt's handoff boundary, so
    the restamp still waits on the push."""
    mint, it = _red_iteration(store)
    _close(store, it["digest"])
    _comment(store, it["fix"], "handoff: no-op: the ids were already green")
    _comment(store, it["fix"], "handoff: pushed the fix; ship --onto running")
    _close(store, it["fix"])
    parks: list[Any] = []

    def _park(*a: Any) -> bool:
        parks.append(a)
        return True

    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: SHA)
    ctx = Ctx(
        store,
        {"restamp": True, "todo_id": it["restamp"]},
        defer=_park,
    )
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert len(parks) == 1
    assert "no recorded land or verdict" in ctx.chunks[-1][1]
    assert _meta(store, mint.root_id)["release"]["sha"] == SHA


def test_restamp_reads_no_outcome_in_a_non_comment_chunk(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr664485 review: the owed scan reads ``todo_comment`` chunks
    only — a ``no-op:`` line inside a job summary is quoted grammar
    (td604234), not the close's recorded outcome, so a bare ``done``
    still owes proof."""
    mint, it = _red_iteration(store)
    _close(store, it["digest"])
    ord_ = (
        max(
            (int(c.ord) for c in store.chunks.list_chunks_for_ref(it["fix"])),
            default=0,
        )
        + 1
    )
    store.chunks.insert_chunks(
        it["fix"],
        [
            ChunkInsert(
                ord=ord_,
                text="no-op: quoted inside a job summary",
                meta={"chunk_kind": "job_summary"},
            )
        ],
    )
    _close(store, it["fix"])
    parks: list[Any] = []

    def _park(*a: Any) -> bool:
        parks.append(a)
        return True

    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: SHA)
    ctx = Ctx(
        store,
        {"restamp": True, "todo_id": it["restamp"]},
        defer=_park,
    )
    cvp._dispatch(ctx, cvp.SPEC)
    assert ctx.failures == []
    assert len(parks) == 1
    assert "no recorded land or verdict" in ctx.chunks[-1][1]


def _iteration2(store: Store, loop_id: int, first: set[int]) -> dict[str, int]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, meta FROM refs WHERE kind = 'todo' AND parent_id = %s "
            "AND retired_at IS NULL ORDER BY ref_id",
            (loop_id,),
        ).fetchall()
    out: dict[str, int] = {}
    for ref_id, meta in rows:
        if int(ref_id) in first:
            continue
        op = meta.get("op")
        if op == "ci_red_digest":
            out["digest"] = int(ref_id)
    return out


def test_the_cut_is_pinned_to_its_host(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    mint = _cut(store, host="node-a", checkout="/srv/repo")
    _fake_gh_api(monkeypatch, main_sha=SHA2)
    # A pass with no cut recorded yet: not pinned.
    fresh = T.mint_release_pass(store)
    assert rc.validate_submit(store, params={"todo_id": fresh.ids["cut"]}) is None
    for params in (
        {"todo_id": mint.ids["cut"]},
        {"todo_id": mint.ids["cut"], "target_node": "node-b"},
    ):
        refusal = rc.validate_submit(store, params=params)
        assert refusal is not None and "target_node='node-a'" in refusal, refusal
    assert (
        rc.validate_submit(
            store, params={"todo_id": mint.ids["cut"], "target_node": "node-a"}
        )
        is None
    )


def test_recut_reopens_a_gate_an_earlier_cut_opened(store: Store) -> None:
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "green", "31")
    _close(store, mint.ids["gate"])
    R.record_cut(store, mint.ids["cut"], "r8", SHA2, RNG2)
    assert _status(store, mint.ids["gate"]) == "open"
    gate = _meta(store, mint.ids["gate"])
    assert gate["gate"]["args"]["range"] == RNG2 and gate["gate_result"] is None
    assert not gates.evaluate(store, gate["gate"], todo_id=mint.ids["gate"]).open
    # Recording the same cut again leaves a gate it opened alone.
    R.record_ci_verdict(store, SHA2, RNG2, "green", "32")
    _close(store, mint.ids["gate"])
    R.record_cut(store, mint.ids["cut"], "r8", SHA2, RNG2)
    assert _status(store, mint.ids["gate"]) == "done"


# ── ci_red_digest (td573431) ──────────────────────────────────────


def _digest_and_fix(store: Store, loop_id: int, root: int) -> tuple[int, int]:
    """A ``ci_red_digest`` task and a ``run_slice`` fix blocked-by it —
    the release-fix body's first two nodes, minted by hand."""
    with store.tx() as conn:
        digest = store.insert_ref(
            kind="todo",
            slug=None,
            title="Digest the red run",
            meta={"op": "ci_red_digest"},
            parent_id=loop_id,
            conn=conn,
        )
        fix = store.insert_ref(
            kind="todo",
            slug=None,
            title="Fix the failures",
            meta={"op": "run_slice"},
            parent_id=loop_id,
            conn=conn,
        )
        store.add_link(
            src_ref_id=fix.id,
            dst_ref_id=digest.id,
            relation="blocked-by",
            conn=conn,
        )
        for ref in (digest, fix):
            store.add_tag(ref.id, Tag.open(f"plan:{root}"), set_by="agent", conn=conn)
            store.add_tag(
                ref.id,
                Tag.closed("STATUS", "open"),
                set_by="agent",
                replace_prefix=True,
                conn=conn,
            )
    return int(digest.id), int(fix.id)


def _ci_failed_script(checkout: dict[str, Any]) -> Path:
    path = checkout["root"] / "scripts" / "ci-failed"
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    return path


def test_digest_posts_a_masked_brief_on_the_fix_node(
    store: Store, checkout: dict[str, Any]
) -> None:
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    script = _ci_failed_script(checkout)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    assert ctx.failures == []
    assert checkout["argv"] == [[str(script), "31"]]
    token = "ghp_" + "A1b2C3d4" * 4 + "E5f6"  # 36 alnum after ghp_
    _exit(checkout, 0, f"== test-linux ==\n  FAILED t.py::x - leaked {token}\n")
    assert crd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    comments = [
        str(c.text)
        for c in store.chunks.list_chunks_for_ref(fix_id)
        if c.chunk_kind == "todo_comment"
    ]
    assert len(comments) == 1
    text = comments[0]
    assert text.startswith(
        f"brief: release r7 is red at {SHA[:9]} (range {RNG}), check.yml run 31"
    )
    assert token not in text
    assert "<redacted:github token>" in text
    assert "never skip, xfail or loosen a test" in text
    # gr597599: the fix node's escape when main is already green.
    assert "finish with `moot: <sha>` and no commit" in text
    assert text in ctx.chunks[-1][1]


def _blockers(store: Store, todo_id: int) -> set[int]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT dst_ref_id FROM links WHERE src_ref_id = %s "
            "AND relation = 'blocked-by'",
            (todo_id,),
        ).fetchall()
    return {int(r[0]) for r in rows}


def _children(store: Store, parent_id: int) -> list[int]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id FROM refs WHERE kind = 'todo' AND parent_id = %s "
            "AND retired_at IS NULL ORDER BY ref_id",
            (parent_id,),
        ).fetchall()
    return [int(r[0]) for r in rows]


_TWO_FILE_RED = (
    "== test-linux (3.13, 1) ==\n"
    "  FAILED tests/test_alpha.py::test_one - assert 1 == 2\n"
    "  FAILED tests/test_beta.py::test_two - KeyError: 'x'\n"
    "  FAILED tests/test_beta.py::test_three - KeyError: 'y'\n"
    "  ===== 3 failed, 40 passed in 3.00s =====\n"
)


def test_a_red_in_two_files_mints_two_fix_nodes_on_the_release_branch(
    store: Store, checkout: dict[str, Any]
) -> None:
    """release-train T1: the digest clusters the failing ids by test file
    and runs one fixer per cluster — the iteration's own fix node takes
    one cluster, a sibling is minted for the other — each landing on
    ``release/r7`` (``meta.land_target``), each blocking the poll. There
    is no re-cut node."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    it = T.mint_body(store, mint.ids["loop"], "release-fix", iteration=1).ids
    assert set(it) == {"digest", "fix", "restamp", "poll"}
    assert _meta(store, it["fix"])["land_target"] == "release/r7"
    _ci_failed_script(checkout)
    ctx = Ctx(store, {"todo_id": it["digest"]})
    handle = crd.submit(ctx, None)
    _exit(checkout, 0, _TWO_FILE_RED)
    assert crd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures

    fixes = sorted(
        tid
        for tid in _children(store, mint.ids["loop"])
        if _meta(store, tid).get("op") == "run_slice"
    )
    assert len(fixes) == 2 and fixes[0] == it["fix"]
    extra = fixes[1]
    meta = _meta(store, extra)
    assert (meta["op"], meta["land_target"]) == ("run_slice", "release/r7")
    assert f"plan:{mint.root_id}" in {str(t.value) for t in store.tags_for(extra)}
    assert _blockers(store, extra) == {it["digest"]}
    assert _blockers(store, it["restamp"]) == set(fixes)
    assert _blockers(store, it["poll"]) == {it["restamp"]}
    assert _status(store, extra) == "open"

    # largest cluster first: test_beta.py (2 ids) on the iteration's fix.
    [beta] = _todo_comments(store, it["fix"])
    [alpha] = _todo_comments(store, extra)
    assert beta.startswith(f"brief: release r7 is red at {SHA[:9]}")
    assert "cluster 1/2: tests/test_beta.py" in beta
    assert "tests/test_beta.py::test_two, tests/test_beta.py::test_three" in beta
    assert f"tests/test_alpha.py (td{extra})" in beta
    assert "cluster 2/2: tests/test_alpha.py" in alpha
    assert "fix only these failing ids: tests/test_alpha.py::test_one." in alpha
    for text in (alpha, beta):
        assert "lander lands it onto release/r7, never main" in text
        assert "never skip, xfail or loosen a test" in text
    body = "\n".join(
        str(c.text)
        for c in store.chunks.list_chunks_for_ref(extra)
        if c.chunk_kind == "todo_body"
    )
    assert "land target: release/r7" in body and "tests/test_alpha.py" in body

    # A retried digest finds both fix nodes and mints no third.
    ctx2 = Ctx(store, {"todo_id": it["digest"]})
    handle2 = crd.submit(ctx2, None)
    _exit(checkout, 0, _TWO_FILE_RED)
    assert crd.poll(ctx2, handle2) is True
    assert ctx2.status == "succeeded", ctx2.failures
    assert (
        len(
            [
                t
                for t in _children(store, mint.ids["loop"])
                if _meta(store, t).get("op") == "run_slice"
            ]
        )
        == 2
    )


def test_cluster_brief_uses_marker(store: Store) -> None:
    """gr661597: each cluster brief carries ``OTHER_CLUSTERS_MARKER``
    once, after its own failing ids — run_slice's acceptance harvest
    stops there, so a slice is gated on its own cluster only."""
    mint = _cut(store)
    it = T.mint_body(store, mint.ids["loop"], "release-fix", iteration=1).ids
    ctx = Ctx(store, {"todo_id": it["digest"]})
    clusters = [
        ("tests/test_alpha.py", ["tests/test_alpha.py::test_one"]),
        ("tests/test_beta.py", ["tests/test_beta.py::test_two"]),
    ]
    posted = crd._cluster_briefs(
        ctx, it["digest"], [it["fix"]], clusters, "brief: head", "digest text"
    )
    assert len(posted) == 2 and posted[0][0] == it["fix"]
    for own_ids, (_tid, brief) in zip(
        ("tests/test_alpha.py::test_one", "tests/test_beta.py::test_two"),
        posted,
        strict=True,
    ):
        assert brief.count(crd.OTHER_CLUSTERS_MARKER) == 1
        own, siblings = brief.split(crd.OTHER_CLUSTERS_MARKER)
        assert own_ids in own
        assert "fix only these failing ids:" in own
        assert siblings.strip().endswith(".")


def test_test_files_failing_on_one_src_module_are_one_cluster() -> None:
    """T1 review: three test files red on the same module's import are one
    fix; an unrelated file stays its own cluster."""
    failures = {
        "tests/test_a.py::t1": "ImportError: cannot import name 'x' from 'precis.foo'",
        "tests/test_b.py::t2": "ModuleNotFoundError: No module named 'precis.foo'",
        "tests/test_c.py::t3": "AttributeError in src/precis/foo.py:12",
        "tests/test_d.py::t4": "assert 1 == 2",
    }
    assert crd.cluster_failures(failures) == [
        (
            "src/precis/foo.py",
            ["tests/test_a.py::t1", "tests/test_b.py::t2", "tests/test_c.py::t3"],
        ),
        ("tests/test_d.py", ["tests/test_d.py::t4"]),
    ]


def test_a_red_in_one_file_keeps_one_fix_node(
    store: Store, checkout: dict[str, Any]
) -> None:
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    it = T.mint_body(store, mint.ids["loop"], "release-fix", iteration=1).ids
    _ci_failed_script(checkout)
    ctx = Ctx(store, {"todo_id": it["digest"]})
    handle = crd.submit(ctx, None)
    _exit(
        checkout,
        0,
        "== test-linux ==\n  FAILED tests/test_alpha.py::test_one - boom\n"
        "  FAILED tests/test_alpha.py::test_two - boom\n"
        "  ===== 2 failed in 1.00s =====\n",
    )
    assert crd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    kids = _children(store, mint.ids["loop"])
    assert sorted(kids) == sorted(it.values())
    [text] = _todo_comments(store, it["fix"])
    assert "cluster" not in text.splitlines()[1]
    assert "lander lands it onto release/r7, never main" in text


# ── release.fix_mode: one owner fixer for the whole red ─────────────

_THREE_CLUSTER_RED = (
    "== test-linux (3.13, 1) ==\n"
    "  FAILED tests/test_alpha.py::test_one - assert 1 == 2\n"
    "  FAILED tests/test_beta.py::test_two - KeyError: 'x'\n"
    "  FAILED tests/test_beta.py::test_three - KeyError: 'y'\n"
    "  FAILED tests/test_gamma.py::test_four - boom\n"
    "  ===== 4 failed, 40 passed in 3.00s =====\n"
)
_RED_IDS = (
    "tests/test_alpha.py::test_one",
    "tests/test_beta.py::test_two",
    "tests/test_beta.py::test_three",
    "tests/test_gamma.py::test_four",
)


def _digest_red(
    store: Store, checkout: dict[str, Any], digest_id: int, red: str
) -> Ctx:
    """Run one ``ci_red_digest`` job on the red ``red`` to completion."""
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    _exit(checkout, 0, red)
    assert crd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    return ctx


def _owner_iteration(
    store: Store, mode: str | None, iteration: int
) -> tuple[T.PlanMint, dict[str, int]]:
    """A red cut r7 with ``release.fix_mode`` set to ``mode`` and the
    release-fix body minted for ``iteration``."""
    if mode is not None:
        psettings.set_setting("release.fix_mode", mode, store=store)
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    it = T.mint_body(store, mint.ids["loop"], "release-fix", iteration=iteration).ids
    return mint, it


def _fixes(store: Store, mint: T.PlanMint) -> list[int]:
    """The loop's ``run_slice`` fix nodes (a pinned one carries a dict op)."""
    out = []
    for tid in _children(store, mint.ids["loop"]):
        op = _meta(store, tid).get("op")
        if op == "run_slice" or (
            isinstance(op, dict) and op.get("type") == "run_slice"
        ):
            out.append(tid)
    return sorted(out)


def test_owner_mode_gives_the_whole_red_to_one_pinned_fixer(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """release.fix_mode=owner (Reto 2026-11-20): a three-cluster red is ONE
    brief on the first fix node naming every failing id, no sibling is
    minted, a second target closes no-op, the node is stamped and pinned
    to the ladder's top rung and says so in a comment."""
    use_lanes(monkeypatch)
    mint, it = _owner_iteration(store, "owner", 1)
    # A second live fix node blocked-by the digest (a sibling a cluster
    # round minted): the owner path closes it.
    [spare] = T.mint_release_fix_clusters(
        store, it["digest"], it["fix"], ["tests/test_spare.py"]
    )
    _ci_failed_script(checkout)
    ctx = _digest_red(store, checkout, it["digest"], _THREE_CLUSTER_RED)

    assert _fixes(store, mint) == sorted([it["fix"], spare])  # none minted
    [brief, pin_note] = _todo_comments(store, it["fix"])
    assert brief.startswith(f"brief: release r7 is red at {SHA[:9]}")
    for tid in _RED_IDS:
        assert tid in brief
    assert "owner: this session owns every failure of check.yml run 31" in brief
    assert "release.fix_mode=owner, iteration 1" in brief
    assert "tests/test_beta.py: tests/test_beta.py::test_two, " in brief  # index
    assert crd.OTHER_CLUSTERS_MARKER not in brief
    assert "incomplete" not in brief
    assert f"Read {crd.RELEASE_FIX_RUNBOOK} in your worktree first" in brief
    assert "`unfixed: <test id> — <why>`" in brief
    assert "lander lands it onto release/r7, never main" in brief
    assert "never skip, xfail or loosen a test" in brief
    # scope paragraph first, the digest after it, the rule last
    assert brief.index("owner: this session") < brief.index("FAILED tests/test_alpha")
    assert brief.rstrip().endswith("the dispatcher files those.")

    meta = _meta(store, it["fix"])
    assert R.RELEASE_FIX_OWNER_KEY == "release_fix_owner"
    assert meta["release_fix_owner"] == {
        "mode": "owner",
        "iteration": 1,
        "run_id": "31",
    }
    assert meta["land_target"] == "release/r7"
    assert meta["op"] == {"type": "run_slice", "params": {"model": "claude-opus-5-5"}}
    assert pin_note == (
        "ci_red_digest: owner: one fixer owns the whole red "
        "(release.fix_mode=owner, iteration 1) — pinned lane claude-sub "
        "model claude-opus-5-5"
    )
    # The surplus target closed no-op, with its reason, and got no brief.
    assert _status(store, spare) == "done"
    [closed] = _todo_comments(store, spare)
    assert closed.startswith("no-op: one owner fixer") and f"td{it['fix']}" in closed
    assert "release_fix_owner" not in _meta(store, spare)
    assert "owner mode" in ctx.chunks[-1][1] and f"td{it['fix']}" in ctx.chunks[-1][1]
    assert _blockers(store, it["restamp"]) == {it["fix"], spare}


def test_owner_mode_main_land_node_keeps_the_main_rule_and_pins_nothing_without_a_rung(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fix node with no ``meta.land_target`` gets the main form of the
    owner rule; with no enabled rung for its class it stays unpinned and
    the comment says so."""
    monkeypatch.setattr(crd._lanes, "load_lanes", lambda store: ())
    psettings.set_setting("release.fix_mode", "owner", store=store)
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    _digest_red(store, checkout, digest_id, _THREE_CLUSTER_RED)
    [brief, pin_note] = _todo_comments(store, fix_id)
    assert "Fix forward on main; never skip, xfail or loosen a test." in brief
    assert "Land the fix with scripts/ship --quick." in brief
    assert pin_note == (
        "ci_red_digest: owner: one fixer owns the whole red "
        "(release.fix_mode=owner, iteration 1) — unpinned — no enabled rung "
        "for its task class"
    )
    meta = _meta(store, fix_id)
    assert meta["op"] == "run_slice"  # nothing to pin to
    assert meta["release_fix_owner"]["mode"] == "owner"


def test_escalate_mode_splits_iteration_one(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_lanes(monkeypatch)
    mint, it = _owner_iteration(store, "escalate", 1)
    _ci_failed_script(checkout)
    _digest_red(store, checkout, it["digest"], _THREE_CLUSTER_RED)
    assert len(_fixes(store, mint)) == 3  # the three clusters, as today
    assert "release_fix_owner" not in _meta(store, it["fix"])
    assert "cluster 1/3" in _todo_comments(store, it["fix"])[0]


def test_escalate_mode_iteration_two_is_owner(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_lanes(monkeypatch)
    mint, it = _owner_iteration(store, "escalate", 2)
    digest = store.get_ref(kind="todo", id=it["digest"])
    assert digest is not None and str(digest.title).endswith("(iteration 2)")
    _ci_failed_script(checkout)
    _digest_red(store, checkout, it["digest"], _THREE_CLUSTER_RED)
    assert _fixes(store, mint) == [it["fix"]]
    meta = _meta(store, it["fix"])
    assert meta["release_fix_owner"] == {
        "mode": "escalate",
        "iteration": 2,
        "run_id": "31",
    }
    assert meta["op"]["params"] == {"model": "claude-opus-5-5"}
    [brief, _pin] = _todo_comments(store, it["fix"])
    assert "release.fix_mode=escalate, iteration 2" in brief


@pytest.mark.parametrize("mode", [None, "clusters"])
def test_clusters_and_default_mode_split_as_before(
    store: Store, checkout: dict[str, Any], mode: str | None
) -> None:
    mint, it = _owner_iteration(store, mode, 2)
    _ci_failed_script(checkout)
    _digest_red(store, checkout, it["digest"], _THREE_CLUSTER_RED)
    fixes = _fixes(store, mint)
    assert len(fixes) == 3
    for tid in fixes:
        assert "release_fix_owner" not in _meta(store, tid)
        [text] = _todo_comments(store, tid)
        assert crd.OTHER_CLUSTERS_MARKER in text and "owner:" not in text
    assert _meta(store, it["fix"])["op"] == "run_slice"  # no pin


def test_unknown_fix_mode_reads_as_clusters_with_a_warning(
    store: Store, checkout: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    mint, it = _owner_iteration(store, "everyone", 1)
    _ci_failed_script(checkout)
    with caplog.at_level("WARNING", logger="precis.plans.release"):
        _digest_red(store, checkout, it["digest"], _THREE_CLUSTER_RED)
    assert len(_fixes(store, mint)) == 3
    assert "release.fix_mode" in caplog.text and "'everyone'" in caplog.text


def test_a_failed_fix_mode_read_reads_as_clusters_with_a_warning(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    psettings.set_setting("release.fix_mode", "owner", store=store)
    assert R.fix_mode(store) == "owner"

    def boom(store: Store, key: str) -> str | None:
        raise RuntimeError("db down")

    monkeypatch.setattr(psettings, "_db_read_strict", boom)
    with caplog.at_level("WARNING", logger="precis.plans.release"):
        assert R.fix_mode(store) == "clusters"
    assert "settings read failed" in caplog.text


def test_owner_brief_on_an_incomplete_id_list_sends_the_fixer_to_the_run(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_lanes(monkeypatch)
    mint, it = _owner_iteration(store, "owner", 1)
    _ci_failed_script(checkout)
    _digest_red(store, checkout, it["digest"], _PARTLY_PARSED_RED)
    assert _fixes(store, mint) == [it["fix"]]
    [brief, _pin] = _todo_comments(store, it["fix"])
    assert "id list is incomplete" in brief
    assert "id list truncated (+1 more)" in brief
    assert "read the check.yml run 31 (scripts/ci-failed 31)" in brief
    assert "they are yours too" in brief
    assert crd.OTHER_CLUSTERS_MARKER not in brief
    assert "job test-linux (3.13, 2): (ids the digest could not list)" in brief
    for tid in ("tests/test_alpha.py::test_one", "tests/test_gamma.py::test_g"):
        assert tid in brief


def test_a_retried_owner_digest_posts_and_stamps_nothing_new(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_lanes(monkeypatch)
    mint, it = _owner_iteration(store, "owner", 1)
    [spare] = T.mint_release_fix_clusters(
        store, it["digest"], it["fix"], ["tests/test_spare.py"]
    )
    _ci_failed_script(checkout)
    _digest_red(store, checkout, it["digest"], _THREE_CLUSTER_RED)
    before = {tid: _todo_comments(store, tid) for tid in (it["fix"], spare)}
    meta_before = _meta(store, it["fix"])
    assert len(before[it["fix"]]) == 2 and len(before[spare]) == 1

    ctx = _digest_red(store, checkout, it["digest"], _THREE_CLUSTER_RED)
    assert {tid: _todo_comments(store, tid) for tid in before} == before
    assert _meta(store, it["fix"]) == meta_before
    assert _fixes(store, mint) == sorted([it["fix"], spare])
    assert "already on" in ctx.chunks[-1][1]

    # A different run id on the same node is a new red: briefed afresh.
    R.record_ci_verdict(store, SHA, RNG, "red", "32")
    _digest_red(store, checkout, it["digest"], _THREE_CLUSTER_RED)
    assert len(_todo_comments(store, it["fix"])) == 4
    assert _meta(store, it["fix"])["release_fix_owner"]["run_id"] == "32"


def test_owner_rules_keep_the_escapes_run_slice_matches() -> None:
    """The owner rule's release and main forms keep the existing rule
    verbatim: the escape lines still satisfy run_slice's regexes, and the
    runbook sentence follows them."""
    release = crd._OWNER_RELEASE_RULE.format(target="release/r7")
    [verified] = re.findall(r"`(verified:[^`]*)`", release)
    match = rs._FIX_VERIFIED_RE.match(verified)
    assert match is not None
    assert rs._FIX_VERIFIED_GREEN_RE.search(match.group(1))
    assert crd._RELEASE_RULE.format(target="release/r7") in release
    [moot] = re.findall(r"`(moot:[^`]*)`", crd._OWNER_RULE)
    assert rs._MOOT_LINE_RE.match(moot)
    assert crd._RULE in crd._OWNER_RULE
    for rule in (release, crd._OWNER_RULE):
        assert f"Read {crd.RELEASE_FIX_RUNBOOK} in your worktree first" in rule
        assert "add a line under Traps in the same commit" in rule
        assert "`gripe: <what ran, what you expected, what happened>`" in rule
    assert crd.RELEASE_FIX_RUNBOOK == "docs/runbooks/release-fix.md"


def test_the_owner_rule_points_at_a_runbook_that_exists() -> None:
    """The brief sends the fixer to this file as its only memory of the
    build process (a builder lane cannot read graph memory): a dangling
    path, a missing Traps section or marker lines the dispatcher does not
    parse would each leave it with nothing."""
    from precis.workers import release_fix_handoff as handoff

    runbook = Path(__file__).resolve().parent.parent / crd.RELEASE_FIX_RUNBOOK
    text = runbook.read_text(encoding="utf-8")
    assert "\n## Traps\n" in text
    for marker in ("gripe:", "unfixed:"):
        assert f"`{marker} " in text and f"`{marker} " in crd._OWNER_TAIL
    # the lines the runbook and the rule ask for are the ones that get filed
    sample = (
        "gripe: the lander refused a land for a file the fix never touched\n"
        "unfixed: tests/test_x.py::test_y — needs a schema change\n"
    )
    want = (
        ["the lander refused a land for a file the fix never touched"],
        ["tests/test_x.py::test_y — needs a schema change"],
    )
    assert handoff.parse_markers(sample) == want
    # a session formats its hand-off; a bulleted, bold or backticked marker
    # line is the same line, and marks inside the text stay
    formatted = (
        "- `gripe: the lander refused a land for a file the fix never touched`\n"
        "  * **unfixed:** tests/test_x.py::test_y — needs a schema change\n"
    )
    assert handoff.parse_markers(formatted) == want
    assert handoff.parse_markers("gripe: the lint flagged `__init__`\n")[0] == [
        "the lint flagged `__init__`"
    ]
    # prose that merely mentions the word files nothing
    assert handoff.parse_markers("I had one gripe: the suite is slow today\n") == (
        [],
        [],
    )


def test_digest_fails_without_a_red_verdict_run_id(
    store: Store, checkout: dict[str, Any]
) -> None:
    mint = _cut(store)
    # A green on the cut's sha, a red on another sha, and a red with no
    # run id — none names a run to digest.
    R.record_ci_verdict(store, SHA2, RNG2, "red", "32")
    R.record_ci_verdict(store, SHA, RNG, "red", "")
    digest_id, _fix = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    ctx = Ctx(store, {"todo_id": digest_id})
    assert crd.submit(ctx, None) is None
    assert "no red verdict with a run id for r7" in ctx.failures[0]
    assert checkout["argv"] == []


def test_digest_failure_masks_secrets_in_the_log_tail(
    store: Store, checkout: dict[str, Any]
) -> None:
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, _fix = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    token = "ghp_" + "A1b2C3d4" * 4 + "E5f6"  # 36 alnum after ghp_
    _exit(checkout, 1, f"ci-failed: gh run view 31 --log-failed: {token}\n")
    assert crd.poll(ctx, handle) is True
    assert ctx.status is None
    assert len(ctx.failures) == 1
    assert "exit 1" in ctx.failures[0]
    assert token not in ctx.failures[0]
    assert "<redacted:github token>" in ctx.failures[0]


def test_digest_auth_refusal_names_the_token_probe_masked(
    store: Store, checkout: dict[str, Any]
) -> None:
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, _fix = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    token = "ghp_" + "A1b2C3d4" * 4 + "E5f6"  # 36 alnum after ghp_
    _exit(
        checkout,
        1,
        f"ci-failed: gh run view 31 --log-failed failed (1): gh: HTTP 403: "
        f"Resource not accessible by integration {token}\n",
    )
    assert crd.poll(ctx, handle) is True
    assert ctx.status is None
    assert len(ctx.failures) == 1
    assert "HTTP 403" in ctx.failures[0]
    assert "token probe" in ctx.failures[0]
    assert "params.probe=true" in ctx.failures[0]
    assert "params.run_id=31" in ctx.failures[0]
    assert token not in ctx.failures[0]


def test_digest_fails_with_no_fix_node_to_brief(
    store: Store, checkout: dict[str, Any]
) -> None:
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    with store.tx() as conn:
        digest = store.insert_ref(
            kind="todo",
            slug=None,
            title="Digest the red run",
            meta={"op": "ci_red_digest"},
            parent_id=mint.ids["loop"],
            conn=conn,
        )
        store.add_tag(
            digest.id,
            Tag.open(f"plan:{mint.root_id}"),
            set_by="agent",
            conn=conn,
        )
    _ci_failed_script(checkout)
    ctx = Ctx(store, {"todo_id": int(digest.id)})
    handle = crd.submit(ctx, None)
    assert ctx.failures == []
    _exit(checkout, 0, "== lint ==\n  Found 1 error.\n")
    assert crd.poll(ctx, handle) is True
    assert ctx.status is None
    assert "no run_slice todo" in ctx.failures[0]


def _gh_run_stub(
    state: dict[str, Any] | None, *, rerun_rc: int = 0, rerun_err: str = ""
) -> tuple[Any, list[list[str]]]:
    """A ``crd._gh`` fake for the infra ruling: ``gh run view --json``
    answers ``state`` (``None`` reads as a failed read); ``gh run
    rerun`` exits ``rerun_rc``. ``calls`` records every argv."""
    calls: list[list[str]] = []

    def fake(args: list[str]) -> Any:
        calls.append(list(args))
        if args[:2] == ["run", "view"]:
            if state is None:
                return SimpleNamespace(returncode=1, stdout="", stderr="boom")
            return SimpleNamespace(returncode=0, stdout=json.dumps(state), stderr="")
        if args[:2] == ["run", "rerun"]:
            return SimpleNamespace(
                returncode=rerun_rc,
                stdout="",
                stderr=rerun_err or ("refused" if rerun_rc else ""),
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return fake, calls


def test_digest_infra_red_fires_one_rerun_and_parks_the_loop(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr611682: a jobless startup-failed run is an INFRA red, not a
    test red — the digest fires ``gh run rerun`` once and parks on the
    verdict; the fix node stays open so the loop waits instead of
    re-cutting and republishing the same sha."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    fake, calls = _gh_run_stub(
        {"status": "completed", "conclusion": "failure", "jobs": [], "attempt": 1}
    )
    monkeypatch.setattr(crd, "_gh", fake)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    assert ctx.failures == []
    _exit(checkout, 0, "ci-failed: no failed-job log lines\n")
    assert crd.poll(ctx, handle) is False  # parked on the rerun, not done
    assert ctx.status is None and ctx.failures == []
    assert calls == [
        ["run", "view", "31", "--json", crd._RUN_STATE_JSON],
        ["run", "rerun", "31"],
    ]
    assert _status(store, fix_id) == "open"  # never the no-op close
    assert handle.get("not_before") and handle["parks"] == 1
    assert _meta(store, digest_id)[crd._INFRA_RERUN_KEY]["run_id"] == "31"
    comments = _todo_comments(store, fix_id)
    assert len(comments) == 1
    assert comments[0].startswith("note:")
    assert "infra" in comments[0] and "gh run rerun 31" in comments[0]
    # The plan root carries the same note — the wait is a plan-level fact.
    assert comments[0] in _todo_comments(store, mint.root_id)
    # The loop does not iterate: the fix node is open and blocked-by the
    # digest, so nothing dispatches under it.
    pd.run_pass(store)
    assert _jobs_under(store, fix_id) == []

    # The re-digest of a still-jobless attempt-2 run — the asked-for
    # rerun, fired by hand or by this node — never fires another.
    handle["not_before"] = "2000-01-01T00:00:00Z"
    assert crd.poll(ctx, handle) is False  # ci-failed relaunched
    _exit(checkout, 0, "ci-failed: no failed-job log lines\n")
    fake2, calls2 = _gh_run_stub(
        {"status": "completed", "conclusion": "failure", "jobs": [], "attempt": 2}
    )
    monkeypatch.setattr(crd, "_gh", fake2)
    assert crd.poll(ctx, handle) is False  # still parked — no second fire
    assert calls2 == [["run", "view", "31", "--json", crd._RUN_STATE_JSON]]
    assert _status(store, fix_id) == "open"


def test_digest_infra_red_on_a_superseded_run_closes_moot_without_rerun(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr685062: the infra rerun may only fire on the current release
    head — rerunning a superseded run cancels the live gate run through
    the branch concurrency group. A run state whose headSha is not the
    release branch's head means: no ``gh run rerun``, no
    ``ci_infra_rerun`` marker, the fix nodes close moot and the job
    succeeds."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    fake, calls = _gh_run_stub(
        {
            "status": "completed",
            "conclusion": "failure",
            "jobs": [],
            "attempt": 1,
            "headSha": SHA,
        }
    )
    monkeypatch.setattr(crd, "_gh", fake)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)  # the head is still SHA: submit's guard passes
    assert ctx.failures == []
    # The branch moves while the digest runs: the infra ruling re-reads it.
    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: SHA2)
    _exit(checkout, 0, "ci-failed: no failed-job log lines\n")
    assert crd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert calls == [["run", "view", "31", "--json", crd._RUN_STATE_JSON]]
    assert _meta(store, digest_id).get(crd._INFRA_RERUN_KEY) is None
    assert _status(store, fix_id) == "done"
    comments = _todo_comments(store, fix_id)
    assert len(comments) == 1
    assert comments[0].startswith("moot:")
    assert "run 31 is at" in comments[0]
    assert f"release head is {SHA2[:9]}" in comments[0]
    assert "superseded" in comments[0]


def test_digest_infra_red_parks_when_the_release_head_is_unreadable(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr685062: an unreadable release head means the superseded check
    cannot run — the job parks (firing nothing) and re-reads instead of
    guessing."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    fake, calls = _gh_run_stub(
        {
            "status": "completed",
            "conclusion": "failure",
            "jobs": [],
            "attempt": 1,
            "headSha": SHA,
        }
    )
    monkeypatch.setattr(crd, "_gh", fake)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)  # the head is still readable here
    assert ctx.failures == []
    # The head turns unreadable while the digest runs.
    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: None)
    _exit(checkout, 0, "ci-failed: no failed-job log lines\n")
    assert crd.poll(ctx, handle) is False  # parked, nothing fired
    assert not any(c[:2] == ["run", "rerun"] for c in calls)
    assert _meta(store, digest_id).get(crd._INFRA_RERUN_KEY) is None
    assert _status(store, fix_id) == "open"
    assert handle.get("not_before") and handle["parks"] == 1


def test_digest_infra_red_on_the_current_head_reruns_as_before(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr685062: when the run's head IS the release head the guard
    changes nothing — the rerun fires once, the marker is stamped and
    the loop parks on the verdict."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    fake, calls = _gh_run_stub(
        {
            "status": "completed",
            "conclusion": "failure",
            "jobs": [],
            "attempt": 1,
            "headSha": SHA,
        }
    )
    monkeypatch.setattr(crd, "_gh", fake)
    monkeypatch.setattr(cvp, "fetch_head", lambda repo, branch: SHA)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    _exit(checkout, 0, "ci-failed: no failed-job log lines\n")
    assert crd.poll(ctx, handle) is False  # parked on the rerun, not done
    assert calls == [
        ["run", "view", "31", "--json", crd._RUN_STATE_JSON],
        ["run", "rerun", "31"],
    ]
    assert _meta(store, digest_id)[crd._INFRA_RERUN_KEY]["run_id"] == "31"
    assert _status(store, fix_id) == "open"


def test_digest_infra_red_uses_failed_rerun_when_jobs_failed(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run whose failed jobs' logs are unreadable is also 'no failing
    test in the logs': the rerun re-fires those legs with ``--failed``
    (a full rerun is only needed when no job ever ran)."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    fake, calls = _gh_run_stub(
        {
            "status": "completed",
            "conclusion": "failure",
            "jobs": [{"name": "lint", "conclusion": "failure"}],
            "attempt": 1,
        }
    )
    monkeypatch.setattr(crd, "_gh", fake)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    _exit(checkout, 0, "ci-failed: no failed-job log lines\n")
    assert crd.poll(ctx, handle) is False
    assert calls == [
        ["run", "view", "31", "--json", crd._RUN_STATE_JSON],
        ["run", "rerun", "31", "--failed"],
    ]
    assert _status(store, fix_id) == "open"


def test_digest_infra_red_turned_green_records_and_closes_noop(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rerun landed green between the ``ci-failed`` read and the
    ruling read: the stale red row is replaced by a recorded green — the
    tests-green gate opens on it — and the fix nodes close no-op."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    fake, calls = _gh_run_stub(
        {
            "status": "completed",
            "conclusion": "success",
            "jobs": [{"name": "lint", "conclusion": "success"}],
            "attempt": 2,
        }
    )
    monkeypatch.setattr(crd, "_gh", fake)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    _exit(checkout, 0, "ci-failed: no failed-job log lines\n")
    assert crd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert not any(c[:2] == ["run", "rerun"] for c in calls)
    assert _status(store, fix_id) == "done"
    comments = _todo_comments(store, fix_id)
    assert len(comments) == 1
    assert comments[0].startswith("no-op:") and "green now" in comments[0]
    newest = gates._newest_verdict(store, SHA, RNG)
    assert newest is not None and newest["verdict"] == "green"
    assert gates.evaluate(
        store,
        {"kind": "tests-green", "args": {"range": RNG}},
        todo_id=mint.ids["gate"],
    ).open


def test_digest_infra_red_past_the_park_cap_posts_blocked_and_fails(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Still jobless after the asked-for rerun (attempt >= 2 — by this
    node or by hand): never fire another; past the park cap the job
    fails with deduped ``blocked:`` notes on the plan and the fix node —
    the tick retries, then files the ask."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    fake, calls = _gh_run_stub(
        {"status": "completed", "conclusion": "failure", "jobs": [], "attempt": 2}
    )
    monkeypatch.setattr(crd, "_gh", fake)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    handle["parks"] = crd._PARK_CAP
    _exit(checkout, 0, "ci-failed: no failed-job log lines\n")
    assert crd.poll(ctx, handle) is True
    assert ctx.status is None and len(ctx.failures) == 1
    assert "infra red" in ctx.failures[0]
    # attempt 2 means a rerun was already asked for — none fired here.
    assert not any(c[:2] == ["run", "rerun"] for c in calls)
    assert _status(store, fix_id) == "open"
    comments = _todo_comments(store, fix_id)
    assert len(comments) == 1
    assert comments[0].startswith("blocked:") and "run 31" in comments[0]
    plan_blocked = [
        c for c in _todo_comments(store, mint.root_id) if c.startswith("blocked:")
    ]
    assert plan_blocked == [comments[0]]
    # The stamp routes the retry-cap ask to the coordinator.
    assert "infra red" in ctx.stamped[crd.COORDINATOR_ASK_KEY]

    # A retried digest posts no second blocked: note for the same run.
    ctx2 = Ctx(store, {"todo_id": digest_id})
    handle2 = crd.submit(ctx2, None)
    handle2["parks"] = crd._PARK_CAP
    _exit(checkout, 0, "ci-failed: no failed-job log lines\n")
    assert crd.poll(ctx2, handle2) is True
    assert _todo_comments(store, fix_id) == comments


def test_digest_infra_red_rerun_refused_posts_blocked_and_fails(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The credential cannot write Actions (a 403): the refusal is
    noted once on the plan and the fix node and the job fails — the
    escalation is the tick's retry ladder, not a wait."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    fake, calls = _gh_run_stub(
        {"status": "completed", "conclusion": "failure", "jobs": [], "attempt": 1},
        rerun_rc=1,
        rerun_err="gh: Resource not accessible by integration (HTTP 403)",
    )
    monkeypatch.setattr(crd, "_gh", fake)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    _exit(checkout, 0, "ci-failed: no failed-job log lines\n")
    assert crd.poll(ctx, handle) is True
    assert ctx.status is None and len(ctx.failures) == 1
    assert "infra red" in ctx.failures[0] and "refused" in ctx.failures[0]
    assert calls[-1] == ["run", "rerun", "31"]
    assert _status(store, fix_id) == "open"
    comments = _todo_comments(store, fix_id)
    assert len(comments) == 1
    assert comments[0].startswith("blocked:")
    assert "refused" in comments[0] and "Actions write" in comments[0]
    assert comments[0] in [
        c for c in _todo_comments(store, mint.root_id) if c.startswith("blocked:")
    ]
    # The stamp routes the retry-cap ask to the coordinator.
    assert "refused" in ctx.stamped[crd.COORDINATOR_ASK_KEY]


def _fail_digest_job(store: Store, digest_id: int, why: str, *, coord: bool) -> int:
    """The row the executor leaves for a failed ``ci_red_digest`` job:
    the job_event tail plus STATUS:failed (:func:`_fail_job`), and for
    an :func:`crd._infra_blocked` exit the ``ctx.set_meta`` stamp the
    tick reads (:data:`crd.COORDINATOR_ASK_KEY`)."""
    ref = store.insert_ref(
        kind="job",
        slug=None,
        title="ci_red_digest job",
        meta={"job_type": "ci_red_digest"},
        parent_id=digest_id,
    )
    job_id = int(ref.id)
    if coord:
        store.stamp_ref_meta(job_id, {crd.COORDINATOR_ASK_KEY: why})
    _fail_job(store, job_id, why)
    return job_id


def test_coordinator_ask_key_matches_plan_dispatch() -> None:
    """``plan_dispatch`` restates the key ``ci_red_digest`` stamps (the
    dependency stays one-way); the two spellings must never drift."""
    assert pd.COORDINATOR_ASK_KEY == crd.COORDINATOR_ASK_KEY == "coordinator_ask"


def test_infra_blocked_stamp_routes_the_cap_ask_to_the_coordinator(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """td612107 review: a persistent infra red stamps the failed job, so
    the retry cap files an ``ask-coordinator`` ask blocking the digest
    node — the coordinator's call, not a generic lane-retry ask. Closing
    the ask re-arms the node."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, _fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    fake, _calls = _gh_run_stub(
        {"status": "completed", "conclusion": "failure", "jobs": [], "attempt": 2}
    )
    monkeypatch.setattr(crd, "_gh", fake)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    handle["parks"] = crd._PARK_CAP
    _exit(checkout, 0, "ci-failed: no failed-job log lines\n")
    assert crd.poll(ctx, handle) is True
    stamp = str(ctx.stamped[crd.COORDINATOR_ASK_KEY])
    assert "infra red" in stamp

    # The tick's retries spent with the newest stamped: the cap ask goes
    # to the coordinator.
    _fail_digest_job(
        store, digest_id, "ci_red_digest: scripts/ci-failed exit 1", coord=False
    )
    _fail_digest_job(store, digest_id, stamp, coord=True)
    res = pd.run_pass(store)
    assert res.asks == 1
    (ask_id,) = _asks_under(store, mint.root_id)
    tags = {str(t.value) for t in store.tags_for(ask_id)}
    assert {"ask-coordinator", "ask-user", "showstopper"} <= tags
    assert f"plan:{mint.root_id}" in tags
    meta = _meta(store, ask_id)
    assert meta["ask"]["blocks"] == f"td{digest_id}"
    assert meta["ask"]["options"] == ["acknowledged"]
    assert "infra red" in meta["ask"]["context"]
    with store.pool.connection() as conn:
        link = conn.execute(
            "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
            "AND relation = 'blocked-by'",
            (digest_id, ask_id),
        ).fetchone()
    assert link is not None

    # The open ask dedupes the cap mint; answering it re-arms the node
    # for a re-digest.
    assert pd.run_pass(store).asks == 0
    store.add_tag(
        ask_id, Tag.closed("STATUS", "done"), set_by="system", replace_prefix=True
    )
    # The loop rides the poll's blocked-by edge; closing it lifts the
    # subtree hold so the re-armed node can dispatch.
    _close(store, mint.ids["poll"])
    res = pd.run_pass(store)
    assert res.asks == 0
    assert _meta(store, digest_id)["rearmed_by_ask"] == ask_id
    jobs = _jobs_under(store, digest_id)
    assert len(jobs) == 3  # the re-arm minted a fresh digest job
    assert jobs[-1][1]["job_type"] == "ci_red_digest"


def test_an_unstamped_digest_cap_files_the_plain_ask(store: Store) -> None:
    """The stamp discriminates: capped digest failures without it keep
    the generic retry-cap ask — ``ask-user`` + ``showstopper``, never
    ``ask-coordinator``."""
    mint = _cut(store)
    digest_id, _fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    why = "ci_red_digest: scripts/ci-failed exit 1"
    _fail_digest_job(store, digest_id, why, coord=False)
    _fail_digest_job(store, digest_id, why, coord=False)
    res = pd.run_pass(store)
    assert res.asks == 1
    (ask_id,) = _asks_under(store, mint.root_id)
    tags = {str(t.value) for t in store.tags_for(ask_id)}
    assert {"ask-user", "showstopper"} <= tags
    assert "ask-coordinator" not in tags


def test_digest_parks_and_recovers_a_still_running_run(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run still in progress prints the ``… lines yet`` marker: that is
    a deferral, never the no-op close — the handle parks on
    ``not_before``, nothing closes, and once the marker passes the same
    run is digested again. The finished run's marker then takes the
    infra ruling — here landing green, which closes the fix no-op."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    script = _ci_failed_script(checkout)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    assert ctx.failures == []
    _exit(
        checkout,
        0,
        "ci-failed: run 31 still in_progress; no failed-job log lines yet\n",
    )
    assert crd.poll(ctx, handle) is False  # parked, not done
    assert ctx.status is None and ctx.failures == []
    assert _status(store, fix_id) == "open"  # no no-op close
    assert "pid" not in handle and handle.get("not_before")
    assert handle["parks"] == 1
    assert "re-digest after" in ctx.chunks[-1][1]

    # Before not_before the job stays parked; at it ci-failed runs again
    # on the same run.
    assert crd.poll(ctx, handle) is False
    assert checkout["argv"] == [[str(script), "31"]]
    handle["not_before"] = "2000-01-01T00:00:00Z"
    assert crd.poll(ctx, handle) is False  # relaunched, run in flight
    assert checkout["argv"] == [[str(script), "31"], [str(script), "31"]]
    assert "not_before" not in handle and handle["run_id"] == "31"
    assert handle["parks"] == 1

    # The completed run's marker takes the infra ruling (gr611682): the
    # run landed green between reads, so the stale red is recorded green
    # and the fix closes no-op.
    fake, _calls = _gh_run_stub(
        {"status": "completed", "conclusion": "success", "jobs": [], "attempt": 2}
    )
    monkeypatch.setattr(crd, "_gh", fake)
    _exit(checkout, 0, "ci-failed: no failed-job log lines\n")
    assert crd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert _status(store, fix_id) == "done"


def test_digest_still_running_past_the_park_cap_fails(
    store: Store, checkout: dict[str, Any]
) -> None:
    """Past ``_PARK_CAP`` waits a wedged in-progress run fails the job;
    the plan tick re-dispatches within the node's retries."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    handle["parks"] = crd._PARK_CAP
    _exit(
        checkout,
        0,
        "ci-failed: run 31 still in_progress; no failed-job log lines yet\n",
    )
    assert crd.poll(ctx, handle) is True
    assert ctx.status is None
    assert len(ctx.failures) == 1
    assert "still in progress" in ctx.failures[0]
    assert _status(store, fix_id) == "open"


def test_digest_auth_check_scopes_to_the_scripts_own_lines(
    store: Store, checkout: dict[str, Any]
) -> None:
    """``_AUTH_RE`` reads the script's ``ci-failed:`` stderr lines only:
    'HTTP 403' inside digested log content (a partial digest after a
    metadata-read exit 1) never names the token probe."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    _exit(
        checkout,
        1,
        "ci-failed: gh run view 31 --json unreadable: exit 1: boom\n"
        "== test-linux ==\n"
        "  FAILED t.py::x - fixture answered HTTP 403\n",
    )
    assert crd.poll(ctx, handle) is True
    assert len(ctx.failures) == 1
    assert "exit 1" in ctx.failures[0]
    assert "token probe" not in ctx.failures[0]
    assert _status(store, fix_id) == "open"


def test_probe_reports_the_permission_line(
    store: Store, checkout: dict[str, Any]
) -> None:
    script = _ci_failed_script(checkout)
    ctx = Ctx(store, {"probe": True, "run_id": "445"})
    handle = crd.submit(ctx, None)
    assert ctx.failures == []
    assert checkout["argv"] == [[str(script), "445", "--probe"]]
    _exit(
        checkout,
        0,
        "probe: status=403 accepted-permissions=contents=read run=445\n",
    )
    assert crd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert ctx.stamped["ci_probe"] == {
        "status": "403",
        "accepted_permissions": "contents=read",
        "run": "445",
    }
    assert (
        "probe: status=403 accepted-permissions=contents=read run=445"
        in ctx.chunks[-1][1]
    )


def test_digest_dispatch_is_pinned_to_the_cut_host(store: Store) -> None:
    mint = _cut(store, host="node-a", checkout="/srv/repo")
    for key in ("cut", "poll"):
        _close(store, mint.ids[key])
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    pd.run_pass(store)
    _job, meta = _only_job(store, digest_id)
    assert meta["job_type"] == "ci_red_digest"
    assert meta["executor"] == "ssh_node"
    assert meta["params"] == {"todo_id": digest_id, "target_node": "node-a"}
    assert _jobs_under(store, fix_id) == []  # still blocked by the digest


def _todo_comments(store: Store, todo_id: int) -> list[str]:
    return [
        str(c.text)
        for c in store.chunks.list_chunks_for_ref(todo_id)
        if c.chunk_kind == "todo_comment"
    ]


def _gh_stub_responses(jobs: list[dict[str, Any]], logs: dict[str, str]) -> Any:
    """A ``crd._gh`` fake: the run's jobs list on the runs endpoint, the
    per-job log text on each ``actions/jobs/<id>/logs`` read."""

    def fake(args: list[str]) -> Any:
        endpoint = args[-1]
        if "/actions/runs/" in endpoint:
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"jobs": jobs}), stderr=""
            )
        for jid, text in logs.items():
            if f"/actions/jobs/{jid}/logs" in endpoint:
                return SimpleNamespace(returncode=0, stdout=text, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return fake


def test_digest_blind_sections_are_rescued_through_the_job_log(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr587536 (coordinator addition): the shared stream carried only
    step headers, so the digest is blind; the job itself re-reads the
    failed jobs' logs and posts the FAILED lines it finds — never a
    header-only brief."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    monkeypatch.setattr(
        crd,
        "_gh",
        _gh_stub_responses(
            [{"name": "gate-fast (3.13, 1)", "id": 555, "conclusion": "failure"}],
            {
                "555": (
                    "\x1b[36m+ pytest -q\x1b[0m\n"
                    "FAILED tests/x.py::t - assert 1 == 2\n"
                    "= 1 failed, 9 passed in 3.2s =\n"
                )
            },
        ),
    )
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    assert ctx.failures == []
    _exit(
        checkout,
        0,
        "== gate-fast (3.13, 1) ==\n"
        "  (no signal lines — last 2 of 2 lines)\n"
        "  next: if the job log has FAILED lines, re-read it via gh api\n"
        "  Run pytest\n",
    )
    assert crd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    comments = _todo_comments(store, fix_id)
    assert len(comments) == 1
    text = comments[0]
    assert text.startswith("brief:")
    assert "jobs-logs read" in text
    assert "FAILED tests/x.py::t - assert 1 == 2" in text
    assert "1 failed, 9 passed in 3.2s" in text


def test_digest_still_blind_after_the_rescue_blocks_the_fix(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No FAILED lines anywhere — even in the job logs: the fix node is
    never dispatched on an empty brief. The plan and the fix node each
    get one ``blocked:`` note per run (a retried digest does not
    double-post) and the job fails so the tick retries, then files the
    ask."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    monkeypatch.setattr(
        crd,
        "_gh",
        _gh_stub_responses(
            [{"name": "gate-fast (3.13, 1)", "id": 555, "conclusion": "failure"}],
            {"555": "+ pytest -q\nenv:\n"},
        ),
    )
    blind = (
        "== gate-fast (3.13, 1) ==\n"
        "  (no signal lines — last 1 of 1 lines)\n"
        "  Run pytest\n"
    )
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    _exit(checkout, 0, blind)
    assert crd.poll(ctx, handle) is True
    assert ctx.status is None
    assert "digest is blind" in ctx.failures[0]
    assert _status(store, fix_id) == "open"  # not dispatched, not closed
    comments = _todo_comments(store, fix_id)
    assert len(comments) == 1
    assert comments[0].startswith("blocked:")
    assert "run 31" in comments[0]
    assert "empty brief" in comments[0]
    # The plan carries the same note — the blocked state is a plan-level
    # fact, not only a fix-node one.
    plan_blocked = [
        c for c in _todo_comments(store, mint.root_id) if c.startswith("blocked:")
    ]
    assert plan_blocked == [comments[0]]

    # A retried digest on the same run posts no second blocked: note.
    ctx2 = Ctx(store, {"todo_id": digest_id})
    handle2 = crd.submit(ctx2, None)
    _exit(checkout, 0, blind)
    assert crd.poll(ctx2, handle2) is True
    assert "digest is blind" in ctx2.failures[0]
    assert _todo_comments(store, fix_id) == comments
    assert [
        c for c in _todo_comments(store, mint.root_id) if c.startswith("blocked:")
    ] == plan_blocked


def test_digest_partly_blind_posts_the_signal_it_has(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One shard's FAILED lines plus another's step-header tail is not
    'a blind digest': the rescue still runs for the blind section and
    the brief posts what it has."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    monkeypatch.setattr(
        crd,
        "_gh",
        _gh_stub_responses(
            [{"name": "gate-fast (3.13, 2)", "id": 556, "conclusion": "failure"}],
            {"556": "+ pytest -q\n"},
        ),
    )
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    _exit(
        checkout,
        0,
        "== gate-fast (3.13, 1) ==\n"
        "  FAILED tests/a.py::t1 - boom\n"
        "== gate-fast (3.13, 2) ==\n"
        "  (no signal lines — last 1 of 1 lines)\n"
        "  Run pytest\n",
    )
    assert crd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    comments = _todo_comments(store, fix_id)
    assert len(comments) == 1
    assert comments[0].startswith("brief:")
    assert "FAILED tests/a.py::t1 - boom" in comments[0]


def test_digest_rescue_survives_a_blind_dump_past_the_cap(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rescued FAILED lines are the brief's only real signal: a
    blind dump past ``_DIGEST_CAP`` must not push them off the posted
    comment — the log tail loses the room, the rescue keeps it."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    monkeypatch.setattr(
        crd,
        "_gh",
        _gh_stub_responses(
            [{"name": "gate-fast (3.13, 1)", "id": 555, "conclusion": "failure"}],
            {"555": "+ pytest -q\nFAILED tests/x.py::t - assert 1 == 2\n"},
        ),
    )
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    assert ctx.failures == []
    _exit(
        checkout,
        0,
        "== gate-fast (3.13, 1) ==\n"
        "  (no signal lines — last 2 of 2 lines)\n"
        + "  step noise\n"
        * (crd._DIGEST_CAP // 11 + 50),
    )
    assert crd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    comments = _todo_comments(store, fix_id)
    assert len(comments) == 1
    text = comments[0]
    assert text.startswith("brief:")
    assert "jobs-logs read" in text
    assert "FAILED tests/x.py::t - assert 1 == 2" in text


def test_compose_digest_reserves_the_room_before_composing() -> None:
    """td655162: ``room`` comes off the budget BEFORE the digest
    composes — trimming a composed digest from the right cuts the
    rescued failure lines the tail exists to keep. The tail itself is
    never truncated: only the log head gives room."""
    rescue = (
        "\njobs-logs read:\n== gate-fast ==\n  FAILED tests/x.py::t - assert 1 == 2\n"
    )
    log_text = "== gate-fast ==\n" + "  step noise\n" * (crd._DIGEST_CAP // 10)
    full = crd._compose_digest(log_text, rescue)
    assert len(full) <= crd._DIGEST_CAP
    assert full.endswith("assert 1 == 2\n")
    out = crd._compose_digest(log_text, rescue, room=2000)
    assert len(out) <= 2000
    assert out.endswith("assert 1 == 2\n")
    # No room at all still keeps the whole rescue tail.
    assert crd._compose_digest(log_text, rescue, room=0) == rescue


def test_digest_posts_the_complete_table_and_keeps_evidence_room(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """td655162 review: the complete table is the fixer's only copy —
    every file row posts unbudgeted, while the failure evidence still
    keeps at least half the cap: a long table starves neither the rows
    nor the rescue tail."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    digest_id, fix_id = _digest_and_fix(store, mint.ids["loop"], mint.root_id)
    _ci_failed_script(checkout)
    monkeypatch.setattr(
        crd,
        "_gh",
        _gh_stub_responses(
            [{"name": "gate-fast (3.13, 1)", "id": 555, "conclusion": "failure"}],
            {"555": "+ pytest -q\nFAILED tests/x.py::t - assert 1 == 2\n"},
        ),
    )
    table = "changed files in a..b (ranked by suspicion):\n" + "\n".join(
        f"    src/f{i}.py — 1 commit (+1/-0)" for i in range(200)
    )

    def _table(*a: Any) -> str:
        return table

    monkeypatch.setattr(crd, "_suspects_block", _table)
    ctx = Ctx(store, {"todo_id": digest_id})
    handle = crd.submit(ctx, None)
    assert ctx.failures == []
    _exit(
        checkout,
        0,
        "== gate-fast (3.13, 1) ==\n"
        "  (no signal lines — last 2 of 2 lines)\n"
        + "  step noise\n"
        * (crd._DIGEST_CAP // 11 + 50),
    )
    assert crd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    text = _todo_comments(store, fix_id)[0]
    # Every file row of the complete table posts — first and last.
    assert "src/f0.py — 1 commit (+1/-0)" in text
    assert "src/f199.py — 1 commit (+1/-0)" in text
    assert text.count("src/f") == 200
    # The failure evidence kept at least half the cap (each "  step
    # noise" line is 13 chars).
    assert text.count("step noise") >= crd._DIGEST_CAP // 2 // 13 - 30
    assert "FAILED tests/x.py::t - assert 1 == 2" in text
    assert "never skip, xfail or loosen a test" in text


def test_the_digest_bounds_the_symbol_tail_of_the_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """gr738762: the changed-symbol list grows with the range (57 kB on
    r340) and every session of every fix node reads it — the digest asks
    for the table with a bounded symbol tail."""
    asked: dict[str, Any] = {}

    def _block(_store: Any, _root: Path, **kw: Any) -> str:
        asked.update(kw)
        return "changed files in a..b"

    monkeypatch.setattr(crd._rs, "slice_root", lambda: tmp_path)
    monkeypatch.setattr(crd._factory_git, "git_auth_env", lambda: {})
    monkeypatch.setattr(crd._suspects, "suspects_block", _block)
    ctx = SimpleNamespace(store=None)
    rel = {"sha": "a" * 40, "range": "a..b"}
    assert crd._suspects_block(ctx, rel, "log", {}) == "changed files in a..b"
    assert asked["sym_room"] == crd._SYMBOL_ROOM
    assert 0 < crd._SYMBOL_ROOM <= crd._DIGEST_CAP
    assert "budget" not in asked  # no bound that could reach a file row


# ── release_confirm (td573432) ────────────────────────────────────


def _round_script(checkout: dict[str, Any]) -> Path:
    path = checkout["root"] / "scripts" / "round"
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    return path


def _walk_to_confirm(
    store: Store,
    checkout: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    deploy_log: str = "",
    merge_back: dict[str, Any] | None = {"state": "noop"},  # noqa: B006
) -> tuple[T.PlanMint, int, dict[str, Any]]:
    """Walk a release pass to a succeeded deploy on ``node-a``; the tick
    then dispatches the confirm node. ``deploy_log`` is extra deploy
    output after the ``RELEASE_DEPLOYED`` line. ``merge_back`` is the
    outcome the pass's merge-back node recorded (``None``: it has not
    run) — the confirm holds its retirement script until it is settled.
    Returns ``(mint, confirm job id, the job's params)``."""
    mint = T.mint_release_pass(store)
    ids = mint.ids
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    pd.run_pass(store)
    job, _ = _only_job(store, ids["cut"])
    R.record_cut(
        store,
        ids["cut"],
        "r7",
        SHA,
        RNG,
        repo="o/r",
        host="node-a",
        checkout=str(checkout["root"]),
    )
    _cut_round_row(store, checkout, mint)  # the row release_cut.poll writes
    _succeed(store, job)
    pd.run_pass(store)
    job, _ = _only_job(store, ids["poll"])
    R.record_ci_verdict(store, SHA, RNG, "green", "31")
    _succeed(store, job)
    pd.run_pass(store)
    pd.run_pass(store)
    _comment(store, ids["approval"], "answer: deploy r7")
    pd.run_pass(store)
    job, meta = _only_job(store, ids["deploy"])
    assert meta["params"] == {"todo_id": ids["deploy"], "target_node": "node-a"}
    ctx = Ctx(store, dict(meta["params"]))
    handle = rd.submit(ctx, None)
    assert handle is not None, ctx.failures
    _exit(checkout, 3, f"RELEASE_DEPLOYED: r7 {SHA} {PREV}\n{deploy_log}")
    assert rd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    _succeed(store, job)
    pd.run_pass(store)
    pd.run_pass(store)
    job_id, meta = _only_job(store, ids["confirm"])
    assert (meta["job_type"], meta["executor"]) == ("release_confirm", "ssh_node")
    assert meta["params"] == {"todo_id": ids["confirm"], "target_node": "node-a"}
    if merge_back is not None:
        _record_merge_back(store, mint, merge_back)
    return mint, job_id, dict(meta["params"])


def _record_merge_back(store: Store, mint: T.PlanMint, outcome: dict[str, Any]) -> None:
    """What ``release_merge_back._record`` writes on the plan root."""
    rel = _meta(store, mint.root_id)["release"]
    store.stamp_ref_meta(mint.root_id, {"release": {**rel, "merge_back": outcome}})


def _round_row(n: int, state: str, deploy: dict[str, Any] | None = None) -> str:
    row: dict[str, Any] = {
        "n": n,
        "branch": f"release/r{n}",
        "base": "b" * 40,
        "state": state,
        "owner": {"peer": "main", "host": "node-a"},
    }
    if deploy:
        row["deploy"] = deploy
    return json.dumps(row)


def _fail_job(store: Store, job_id: int, reason: str) -> None:
    """What the executor does when the op fails the job: a job_event tail
    plus STATUS:failed — the retry-cap ask reads both."""
    store.chunks.insert_chunks(
        job_id, [ChunkInsert(ord=0, text=reason, meta={"chunk_kind": "job_event"})]
    )
    store.add_tag(
        job_id, Tag.closed("STATUS", "failed"), set_by="system", replace_prefix=True
    )


def _asks_under(store: Store, root_id: int) -> list[int]:
    """Ask todos under the plan root (the retry-cap / reland asks)."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id FROM refs WHERE kind = 'todo' AND parent_id = %s "
            "AND retired_at IS NULL",
            (root_id,),
        ).fetchall()
    out = []
    for (rid,) in rows:
        tags = {t.value for t in store.tags_for(int(rid))}
        if {"ask-user", "showstopper"} <= tags:
            out.append(int(rid))
    return out


def test_confirm_after_deploy_exit_3_confirms_and_closes(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _round_script(checkout)
    mint, _job, params = _walk_to_confirm(store, checkout, monkeypatch)
    store.record_heartbeat("node-a", meta={"code_sha": SHA})
    # The script already published its own confirm values; the job merges,
    # never overwrites.
    psettings.set_setting(
        "release.round",
        _round_row(
            7,
            "deployed",
            {
                "sha": SHA,
                "confirmed_at": "2026-11-06T11:00:00Z",
                "evidence": "the script's evidence",
            },
        ),
        store=store,
    )
    ctx = Ctx(store, params)
    handle = rcf.submit(ctx, None)
    assert handle is not None, ctx.failures
    text = handle["evidence"]
    assert "web: not attested (release.health_url unset)" in text
    assert checkout["argv"][-1] == [
        str(script),
        "deploy",
        "--confirm-runtime",
        SHA,
        "--runtime-evidence",
        text,
    ]
    _exit(checkout, 0, "confirmed\n")
    assert rcf.poll(ctx, handle) is False  # swapped onto round close
    assert handle["phase"] == "close"
    assert checkout["argv"][-1] == [str(script), "close"]
    _exit(checkout, 0, "closed\n")
    assert rcf.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    rel = _meta(store, mint.root_id)["release"]
    assert rel["confirmed"]["sha"] == SHA
    row = R.read_round(store)
    assert row is not None
    assert row["deploy"]["confirmed_at"] == "2026-11-06T11:00:00Z"
    assert row["deploy"]["evidence"] == "the script's evidence"


def test_probe_mismatch_files_an_ask_and_confirms_nothing(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _round_script(checkout)
    mint, job_id, params = _walk_to_confirm(store, checkout, monkeypatch)
    store.record_heartbeat("node-a", meta={"code_sha": SHA})
    store.record_heartbeat("node-b", meta={"code_sha": SHA2})
    # Rolled out long enough ago that node-b is past the restart window.
    rollout = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    psettings.set_setting(
        "release.round",
        _round_row(7, "deployed", {"sha": SHA, "rollout_at": rollout}),
        store=store,
    )
    launches = list(checkout["argv"])
    ctx = Ctx(store, params)
    assert rcf.submit(ctx, None) is None
    reason = ctx.failures[0]
    assert "probe failed" in reason
    assert "node-b" in reason and SHA2[:12] in reason
    assert checkout["argv"] == launches  # nothing launched

    _fail_job(store, job_id, reason)
    res = pd.run_pass(store)
    assert res.asks == 1
    asks = _asks_under(store, mint.root_id)
    assert len(asks) == 1
    meta = _meta(store, asks[0])
    assert "node-b" in meta["ask"]["context"]
    assert SHA2[:12] in meta["ask"]["context"]
    assert "probe failed" in meta["ask"]["context"]
    with store.pool.connection() as conn:
        link = conn.execute(
            "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
            "AND relation = 'blocked-by'",
            (mint.ids["confirm"], asks[0]),
        ).fetchone()
    assert link is not None
    assert "confirmed" not in _meta(store, mint.root_id)["release"]
    assert R.read_round(store) == json.loads(
        _round_row(7, "deployed", {"sha": SHA, "rollout_at": rollout})
    )


def test_web_sha_mismatch_fails_the_confirm(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _round_script(checkout)
    _mint, _job, params = _walk_to_confirm(store, checkout, monkeypatch)
    store.record_heartbeat("node-a", meta={"code_sha": SHA})
    url = "https://health.example.invalid/healthz"
    psettings.set_setting(rcf.HEALTH_URL_KEY, url, store=store)
    monkeypatch.setattr(
        rcf,
        "_http_get",
        lambda _url: SimpleNamespace(
            status_code=200, headers={rcf.BOOT_SHA_HEADER: SHA2}
        ),
    )
    launches = list(checkout["argv"])
    ctx = Ctx(store, params)
    assert rcf.submit(ctx, None) is None
    reason = ctx.failures[0]
    assert "web reports" in reason and SHA2[:12] in reason
    assert url not in reason and "health.example.invalid" not in reason
    assert checkout["argv"] == launches


def test_web_probe_failure_files_its_own_ask(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr607271 (c): a failed web probe with every worker attesting
    files the ruling ask itself with the evidence — the ``blocked-by``
    edge on the confirm node then suppresses the tick's retry-cap
    mint."""
    _round_script(checkout)
    mint, job_id, params = _walk_to_confirm(store, checkout, monkeypatch)
    store.record_heartbeat("node-a", meta={"code_sha": SHA})
    url = "https://health.example.invalid/healthz"
    psettings.set_setting(rcf.HEALTH_URL_KEY, url, store=store)
    monkeypatch.setattr(
        rcf,
        "_http_get",
        lambda _url: SimpleNamespace(status_code=503, headers={}),
    )
    launches = list(checkout["argv"])
    ctx = Ctx(store, params)
    assert rcf.submit(ctx, None) is None
    reason = ctx.failures[0]
    assert "probe failed" in reason and "web HTTP 503" in reason
    asks = _asks_under(store, mint.root_id)
    assert len(asks) == 1 and f"td{asks[0]}" in reason
    meta = _meta(store, asks[0])
    assert meta["ask"]["blocks"] == f"td{mint.ids['confirm']}"
    assert meta["ask"]["options"] == rcf._WEB_ASK_OPTIONS
    assert "workers all at" in meta["ask"]["context"]
    assert "web HTTP 503" in meta["ask"]["context"]
    assert url not in meta["ask"]["context"]
    with store.pool.connection() as conn:
        link = conn.execute(
            "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
            "AND relation = 'blocked-by'",
            (mint.ids["confirm"], asks[0]),
        ).fetchone()
    assert link is not None
    assert checkout["argv"] == launches  # nothing launched

    # The open ask suppresses the tick's retry-cap mint for the failure.
    _fail_job(store, job_id, reason)
    res = pd.run_pass(store)
    assert res.asks == 0
    assert set(_asks_under(store, mint.root_id)) == set(asks)


def test_confirm_close_failure_still_succeeds(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _round_script(checkout)
    _mint, _job, params = _walk_to_confirm(store, checkout, monkeypatch)
    store.record_heartbeat("node-a", meta={"code_sha": SHA})
    ctx = Ctx(store, params)
    handle = rcf.submit(ctx, None)
    assert handle is not None, ctx.failures
    _exit(checkout, 0, "confirmed\n")
    assert rcf.poll(ctx, handle) is False
    assert checkout["argv"][-1] == [str(script), "close"]
    _exit(checkout, 1, "scripts/round: close failed\n")
    assert rcf.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert ctx.stamped["release_confirm"] == {"rN": "r7", "sha": SHA}
    summary = ctx.chunks[-1][1]
    assert "scripts/round close exit 1" in summary
    assert "deployed/r7" in summary


def test_confirm_close_launch_failure_still_succeeds(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close that never launches still succeeds the job: the release is
    already confirmed and ``scripts/release`` retries the close."""
    script = _round_script(checkout)
    _mint, _job, params = _walk_to_confirm(store, checkout, monkeypatch)
    store.record_heartbeat("node-a", meta={"code_sha": SHA})
    ctx = Ctx(store, params)
    handle = rcf.submit(ctx, None)
    assert handle is not None, ctx.failures
    _exit(checkout, 0, "confirmed\n")
    script.unlink()  # scripts/round gone: the close cannot launch
    assert rcf.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    assert ctx.failures == []
    assert ctx.stamped["release_confirm"] == {"rN": "r7", "sha": SHA}
    summary = ctx.chunks[-1][1]
    assert "scripts/round close failed to launch" in summary
    assert "deployed/r7" in summary


def test_release_confirm_advances_the_row_to_confirmed(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The walk's own deploy write left the row ``deployed``; the
    confirm moves it to ``confirmed`` with a fresh ``state_at``."""
    _round_script(checkout)
    _mint, _job, params = _walk_to_confirm(store, checkout, monkeypatch)
    store.record_heartbeat("node-a", meta={"code_sha": SHA})
    row = R.read_round(store)
    assert row is not None and row["state"] == "deployed"
    assert row["deploy"]["sha"] == SHA and row["deploy"]["rollout_at"]
    row["state_at"] = "2026-01-01T00:00:00Z"  # date it so the new stamp shows
    R.record_round(store, row)
    ctx = Ctx(store, params)
    handle = rcf.submit(ctx, None)
    assert handle is not None, ctx.failures
    _exit(checkout, 0, "confirmed\n")
    assert rcf.poll(ctx, handle) is False
    _exit(checkout, 0, "closed\n")
    assert rcf.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    row = R.read_round(store)
    assert row is not None and row["state"] == "confirmed"
    assert row["state_at"] > "2026-01-01T00:00:00Z"
    assert row["deploy"]["confirmed_at"].endswith("Z")


def test_record_confirm_takes_the_sha_from_the_prod_head(
    store: Store,
) -> None:
    """gr575362 review round 3: a fallback deploy (no ``RELEASE_DEPLOYED``
    line) left the row ``deployed`` with no ``deploy.sha``, and the confirm
    skipped it forever. When the prod head names the confirmed sha the row
    takes it as the deployed sha and moves to ``confirmed``; a prod head on
    another sha keeps the skip."""
    mint = _cut(store)
    _seed_round(store, 7, "deployed", deploy={"rollout_at": "2026-01-01T00:30:00Z"})
    R.record_prod_head(store, SHA, [])
    notes = R.record_confirm(store, mint.ids["deploy"], SHA, "evidence")
    assert any("confirmed" in n for n in notes)
    row = R.read_round(store)
    assert row is not None and row["state"] == "confirmed"
    assert row["deploy"]["sha"] == SHA
    assert row["deploy"]["rollout_at"] == "2026-01-01T00:30:00Z"

    # The prod head on another sha is not deploy evidence for this one.
    _seed_round(store, 7, "deployed", deploy={"rollout_at": "2026-01-01T00:30:00Z"})
    R.record_prod_head(store, SHA2, [])
    notes = R.record_confirm(store, mint.ids["deploy"], SHA, "evidence")
    assert any("deploy.sha absent" in n for n in notes)
    row = R.read_round(store)
    assert row is not None and row["state"] == "deployed"
    assert "sha" not in row["deploy"]


def _stale_beat(store: Store, host: str, code_sha: str, minutes: int = 10) -> None:
    """A heartbeat at ``code_sha`` written *before* the deploy finished:
    the host has not restarted since the rollout. ``minutes`` backdates
    the beat (still inside the 60-minute liveness window)."""
    store.record_heartbeat(host, meta={"code_sha": code_sha})
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE host_heartbeat SET ts = now() - make_interval(mins => %s) "
            "WHERE host = %s",
            (minutes, host),
        )


def test_probe_parks_until_the_worker_restarts(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A heartbeat predating the deploy finish parks the probe; a fresh
    beat at the release sha on the re-probe launches the confirm."""
    script = _round_script(checkout)
    _mint, _job, params = _walk_to_confirm(store, checkout, monkeypatch)
    _stale_beat(store, "node-a", SHA2)
    launches = list(checkout["argv"])
    ctx = Ctx(store, params)
    handle = rcf.submit(ctx, None)
    assert handle is not None and handle["phase"] == "probe", ctx.failures
    assert handle["rn"] == "r7" and handle["sha"] == SHA
    assert ctx.failures == []
    assert checkout["argv"] == launches  # nothing launched while waiting
    # The worker restarts and beats the release sha: the re-probe launches.
    store.record_heartbeat("node-a", meta={"code_sha": SHA})
    handle["not_before"] = "2000-01-01T00:00:00Z"
    assert rcf.poll(ctx, handle) is False
    assert handle["phase"] == "confirm"
    text = handle["evidence"]
    assert checkout["argv"][-1] == [
        str(script),
        "deploy",
        "--confirm-runtime",
        SHA,
        "--runtime-evidence",
        text,
    ]


def _mcp_record(sha: str, instance: str, age_min: float) -> str:
    at = (datetime.now(UTC) - timedelta(minutes=age_min)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return json.dumps({"sha": sha, "started_at": at, "at": at, "instance": instance})


def test_an_answered_mcp_ask_parks_the_probe_until_the_stray_ages_out(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr762430: a stray stack stopped and its ask answered — the re-armed
    confirm neither fails nor asks again while the stray's last stamp is
    still live; once it ages out the re-probe confirms."""
    script = _round_script(checkout)
    mint, _job, params = _walk_to_confirm(store, checkout, monkeypatch)
    store.record_heartbeat("node-a", meta={"code_sha": SHA})
    rollout = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    psettings.set_setting(
        "release.round",
        _round_row(7, "deployed", {"sha": SHA, "rollout_at": rollout}),
        store=store,
    )
    stray = "release.mcp_served.laptop-dev:31043"
    psettings.set_setting(stray, _mcp_record(SHA2, "laptop-dev:31043", 5), store=store)
    ctx = Ctx(store, params)
    assert rcf.submit(ctx, None) is None
    assert "asked in td" in ctx.failures[0]
    asks = _asks_under(store, mint.root_id)
    assert len(asks) == 1
    store.add_tag(
        asks[0], Tag.closed("STATUS", "done"), set_by="system", replace_prefix=True
    )

    ctx = Ctx(store, params)
    launches = list(checkout["argv"])
    handle = rcf.submit(ctx, None)
    assert handle is not None and handle["phase"] == "probe", ctx.failures
    assert ctx.failures == [] and checkout["argv"] == launches
    assert _asks_under(store, mint.root_id) == asks

    psettings.set_setting(
        stray,
        _mcp_record(SHA2, "laptop-dev:31043", rcf._FRESH_MIN + 1),
        store=store,
    )
    handle["not_before"] = "2000-01-01T00:00:00Z"
    assert rcf.poll(ctx, handle) is False
    assert handle["phase"] == "confirm", ctx.failures
    assert checkout["argv"][-1][:4] == [str(script), "deploy", "--confirm-runtime", SHA]


def _status_of(store: Store, ref_id: int) -> str:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
            "WHERE rt.ref_id = %s AND t.namespace = 'STATUS'",
            (ref_id,),
        ).fetchone()
    return str(row[0]) if row else "open"


def test_a_reopened_mcp_ask_closes_as_moot_when_the_confirm_passes(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr762430: the stray kept stamping after the answer, so its ask was
    reopened; once it ages out and the confirm attests, that ask closes
    STATUS:done with one moot comment. Only open MCP asks of this release
    close — another release's stays open."""
    script = _round_script(checkout)
    mint, _job, params = _walk_to_confirm(store, checkout, monkeypatch)
    store.record_heartbeat("node-a", meta={"code_sha": SHA})
    rollout = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    psettings.set_setting(
        "release.round",
        _round_row(7, "deployed", {"sha": SHA, "rollout_at": rollout}),
        store=store,
    )
    stray = "release.mcp_served.laptop-dev:31043"
    psettings.set_setting(stray, _mcp_record(SHA2, "laptop-dev:31043", 5), store=store)
    assert rcf.submit(Ctx(store, params), None) is None
    asks = _asks_under(store, mint.root_id)
    assert len(asks) == 1
    store.add_tag(
        asks[0], Tag.closed("STATUS", "done"), set_by="system", replace_prefix=True
    )
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE ref_tags SET created_at = now() - interval '2 minutes' "
            "WHERE ref_id = %s",
            (asks[0],),
        )
    other = store.insert_ref(
        kind="todo",
        slug=None,
        title="r6 MCP ask",
        meta={"mcp_stale": {"rn": "r6", "instances": ["x:1"]}},
        parent_id=mint.root_id,
    )
    store.add_tag(
        other.id, Tag.closed("STATUS", "open"), set_by="system", replace_prefix=True
    )

    # Still stamping after the answer: the ask is reopened, the probe parks.
    psettings.set_setting(stray, _mcp_record(SHA2, "laptop-dev:31043", 0), store=store)
    ctx = Ctx(store, params)
    handle = rcf.submit(ctx, None)
    assert handle is not None and handle["phase"] == "probe", ctx.failures
    assert _status_of(store, asks[0]) == "open"

    # Stopped at last: the stamp ages out, the confirm attests and the
    # reopened ask is moot.
    psettings.set_setting(
        stray,
        _mcp_record(SHA2, "laptop-dev:31043", rcf._FRESH_MIN + 1),
        store=store,
    )
    handle["not_before"] = "2000-01-01T00:00:00Z"
    assert rcf.poll(ctx, handle) is False
    assert handle["phase"] == "confirm", ctx.failures
    assert checkout["argv"][-1][:4] == [str(script), "deploy", "--confirm-runtime", SHA]
    assert _status_of(store, asks[0]) == "done"
    notes = [
        c.text
        for c in store.chunks.list_chunks_for_ref_by_kind(asks[0], "todo_comment")
    ]
    assert notes[-1] == f"release_confirm: moot — every live instance serves {SHA[:12]}"
    assert sum("moot" in n for n in notes) == 1
    assert _status_of(store, other.id) == "open"
    assert _asks_under(store, mint.root_id) == asks


def test_confirm_holds_the_retirement_until_the_merge_back_settles(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """r335, r336 (2026-11-19): ``round deploy --confirm-runtime`` merges
    the release head into main itself and exits 1 on a conflict the
    pass's merge-back node resolves a few minutes later. An attested
    release parks instead — no script — until the merge-back recorded
    ``merged`` or ``noop``, through its conflict and resolver."""
    script = _round_script(checkout)
    mint, _job, params = _walk_to_confirm(store, checkout, monkeypatch, merge_back=None)
    store.record_heartbeat("node-a", meta={"code_sha": SHA})
    launches = list(checkout["argv"])
    ctx = Ctx(store, params)
    handle = rcf.submit(ctx, None)
    assert handle is not None and handle["phase"] == "probe", ctx.failures
    assert checkout["argv"] == launches
    assert "holding scripts/round deploy --confirm-runtime" in ctx.chunks[-1][1]
    assert "has not put the release head on main yet" in ctx.chunks[-1][1]

    _record_merge_back(store, mint, {"state": "conflict", "resolver": 99})
    for _ in range(2):  # the reason is noted once, not once per look
        handle["not_before"] = "2000-01-01T00:00:00Z"
        assert rcf.poll(ctx, handle) is False
        assert handle["phase"] == "probe"
    notes = [text for _kind, text in ctx.chunks if "holding scripts/round" in text]
    assert len(notes) == 2 and "resolver td99" in notes[-1]
    assert checkout["argv"] == launches and ctx.failures == []

    _record_merge_back(
        store, mint, {"state": "merged", "strategy": "ours", "resolver": 99}
    )
    handle["not_before"] = "2000-01-01T00:00:00Z"
    assert rcf.poll(ctx, handle) is False
    assert handle["phase"] == "confirm"
    assert checkout["argv"][-1][:4] == [str(script), "deploy", "--confirm-runtime", SHA]


def test_the_tick_runs_a_carry_node_on_the_cut_host_and_closes_it(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr741489: the carry node is a ``release_confirm`` job in ``carry``
    mode — pinned like every release op to the host and checkout the cut
    ran in, routed to ``release_carry`` and never to the runtime probe,
    and closed by the tick once its job succeeded."""
    from precis.workers.job_types import release_carry as rcarry

    monkeypatch.setenv("PRECIS_NODE", "node-a")
    mint = _cut(store, host="node-a", checkout=str(checkout["root"]))
    node = T.mint_release_carry(store, mint.root_id, "r7", ["b" * 12], "a" * 40)
    pd.run_pass(store)
    job, meta = _only_job(store, node)
    assert (meta["job_type"], meta["executor"]) == ("release_confirm", "ssh_node")
    params = {"carry": True, "todo_id": node, "target_node": "node-a"}
    assert meta["params"] == params
    # Any other host is refused at dispatch.
    refusal = rcf.validate_submit(store, params={**params, "target_node": "node-b"})
    assert refusal is not None and "node-a" in refusal

    seen: list[tuple[int, Path]] = []

    def carry(store: Any, todo_id: int, root: Path) -> dict[str, Any]:
        seen.append((todo_id, root))
        return {"state": "carried", "pushed": "c" * 40, "picked": {"b" * 12: "c" * 40}}

    monkeypatch.setattr(rcarry, "carry", carry)
    ctx = Ctx(store, params)
    assert rcf.submit(ctx, None) is None
    assert seen == [(node, checkout["root"])]
    assert ctx.status == "succeeded" and ctx.failures == []
    assert ctx.stamped["release_carry"]["state"] == "carried"
    assert "picked bbbbbbbbbbbb as cccccccccccc" in ctx.chunks[-1][1]
    assert checkout["argv"] == []  # no script: not the confirm, not the probe

    _succeed(store, job)
    pd.run_pass(store)
    assert _status(store, node) == "done"
    # An outcome that pushed nothing still ends the job: the gate reads it.
    monkeypatch.setattr(
        rcarry, "carry", lambda *a: {"state": "conflict", "why": "does not apply"}
    )
    ctx = Ctx(store, params)
    assert rcf.submit(ctx, None) is None
    assert ctx.status == "succeeded" and "the carry ask files" in ctx.chunks[-1][1]
    # So does a fault: release_poll retries the carry, never the node's
    # retry cap — its ask would hold the pass open.
    monkeypatch.setattr(
        rcarry,
        "carry",
        lambda *a: {"state": "failed", "why": "origin/main did not fetch"},
    )
    ctx = Ctx(store, params)
    assert rcf.submit(ctx, None) is None
    assert ctx.status == "succeeded" and ctx.failures == []
    assert "the next release_poll tick tries again" in ctx.chunks[-1][1]


def test_confirm_stops_waiting_for_a_merge_back_that_never_settles(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait is bounded: past it the retirement script runs as it did
    before the wait existed, and a conflict fails it into the ask."""
    script = _round_script(checkout)
    _mint, _job, params = _walk_to_confirm(
        store, checkout, monkeypatch, merge_back=None
    )
    store.record_heartbeat("node-a", meta={"code_sha": SHA})
    ctx = Ctx(store, params)
    handle = rcf.submit(ctx, None)
    assert handle is not None and handle["phase"] == "probe", ctx.failures
    long_ago = datetime.now(UTC) - rcf._MERGE_BACK_WAIT - timedelta(minutes=1)
    handle["merge_wait_since"] = long_ago.strftime("%Y-%m-%dT%H:%M:%SZ")
    handle["not_before"] = "2000-01-01T00:00:00Z"
    assert rcf.poll(ctx, handle) is False
    assert handle["phase"] == "confirm"
    assert "running scripts/round deploy --confirm-runtime anyway" in "\n".join(
        text for _kind, text in ctx.chunks
    )
    assert checkout["argv"][-1][:3] == [str(script), "deploy", "--confirm-runtime"]


def test_confirm_with_a_failed_probe_does_not_wait_for_the_merge_back(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The evidence comes first: a deploy that did not take fails at
    once, merge-back or not."""
    _round_script(checkout)
    _mint, _job, params = _walk_to_confirm(
        store, checkout, monkeypatch, merge_back=None
    )
    store.record_heartbeat("node-a", meta={"code_sha": SHA2})
    ctx = Ctx(store, params)
    handle = rcf.submit(ctx, None)
    if handle is not None:  # the restart race parks first; past it, it fails
        assert "merge_wait_since" not in handle
    else:
        assert ctx.failures and "probe failed" in ctx.failures[0]


def test_probe_still_stale_at_the_deadline_files_an_ask(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Still not restarted once the confirm window has passed: the probe
    fails naming the host, its last heartbeat and its sha — the plan
    tick's retry-cap ask goes to a human."""
    _round_script(checkout)
    mint, job_id, params = _walk_to_confirm(store, checkout, monkeypatch)
    _stale_beat(store, "node-a", SHA2, minutes=30)
    launches = list(checkout["argv"])
    ctx = Ctx(store, params)
    handle = rcf.submit(ctx, None)
    assert handle is not None and handle["phase"] == "probe", ctx.failures
    assert checkout["argv"] == launches
    # Re-date the deploy 11 minutes back — still after the beat, but the
    # 10-minute window has passed: the wait is over, the host failed.
    # _deployed_at prefers the round row's deploy.rollout_at, which the
    # walk's release_deploy.poll wrote.
    row = R.read_round(store)
    assert row is not None and row["state"] == "deployed"
    old = (datetime.now(UTC) - timedelta(minutes=11)).strftime("%Y-%m-%dT%H:%M:%SZ")
    row["deploy"]["rollout_at"] = old
    row["state_at"] = old
    R.record_round(store, row)
    handle["not_before"] = "2000-01-01T00:00:00Z"
    assert rcf.poll(ctx, handle) is True
    reason = ctx.failures[0]
    assert "probe failed" in reason
    assert "node-a" in reason and "last heartbeat" in reason
    assert SHA2[:12] in reason and SHA[:12] in reason
    assert checkout["argv"] == launches  # nothing launched

    _fail_job(store, job_id, reason)
    res = pd.run_pass(store)
    assert res.asks == 1
    asks = _asks_under(store, mint.root_id)
    assert len(asks) == 1
    meta = _meta(store, asks[0])
    assert "node-a" in meta["ask"]["context"]
    assert "last heartbeat" in meta["ask"]["context"]
    assert "confirmed" not in _meta(store, mint.root_id)["release"]


def _scope_line(scope: str) -> str:
    """The deploy playbook's bounce-scope report as ansible prints it."""
    return (
        'ok: [node-a] => {"msg": "node-a: bounce_scope='
        f'{scope} changed_paths=1 sample=[CLAUDE.md]"}}\n'
    )


def test_probe_waits_for_a_worker_still_on_the_old_sha(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr645561: a worker that heartbeats the old sha AFTER the deploy
    finished is still rolling — the probe parks (no failure, no ask),
    and the re-probe (clock mocked by rewinding ``not_before``) launches
    the confirm once it beats the release sha."""
    script = _round_script(checkout)
    _mint, _job, params = _walk_to_confirm(store, checkout, monkeypatch)
    store.record_heartbeat("node-a", meta={"code_sha": SHA2})
    launches = list(checkout["argv"])
    ctx = Ctx(store, params)
    handle = rcf.submit(ctx, None)
    assert handle is not None and handle["phase"] == "probe", ctx.failures
    assert ctx.failures == [] and checkout["argv"] == launches
    handle["not_before"] = "2000-01-01T00:00:00Z"
    assert rcf.poll(ctx, handle) is False  # still on the old sha: re-parked
    assert handle["phase"] == "probe" and ctx.failures == []
    store.record_heartbeat("node-a", meta={"code_sha": SHA})
    handle["not_before"] = "2000-01-01T00:00:00Z"
    assert rcf.poll(ctx, handle) is False
    assert handle["phase"] == "confirm", ctx.failures
    assert checkout["argv"][-1][:4] == [str(script), "deploy", "--confirm-runtime", SHA]


def test_probe_old_sha_past_the_window_fails_after_the_backoff(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A runtime range whose worker never rolls: the probe parks through
    the window, then fails naming the host and sha."""
    _round_script(checkout)
    _mint, _job, params = _walk_to_confirm(
        store, checkout, monkeypatch, deploy_log=_scope_line("full")
    )
    store.record_heartbeat("node-a", meta={"code_sha": PREV * 4})
    ctx = Ctx(store, params)
    handle = rcf.submit(ctx, None)
    assert handle is not None and handle["phase"] == "probe", ctx.failures
    row = R.read_round(store)
    assert row is not None
    old = (datetime.now(UTC) - timedelta(minutes=11)).strftime("%Y-%m-%dT%H:%M:%SZ")
    row["deploy"]["rollout_at"] = old
    R.record_round(store, row)
    handle["not_before"] = "2000-01-01T00:00:00Z"
    assert rcf.poll(ctx, handle) is True
    reason = ctx.failures[0]
    assert "probe failed" in reason and "node-a" in reason
    assert (PREV * 4)[:12] in reason and SHA[:12] in reason


def test_probe_accepts_an_unbounced_worker_when_the_deploy_bounced_none(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr645561 (r284): a docs-only range, bounce scope ``none``. The
    worker keeps heartbeating the previous prod sha; the confirm passes
    without a human and the job result says why."""
    script = _round_script(checkout)
    mint, _job, params = _walk_to_confirm(
        store, checkout, monkeypatch, deploy_log=_scope_line("none")
    )
    rel = _meta(store, mint.root_id)["release"]
    assert rel["deploy_scope"] == {"scope": "none", "prev": PREV, "workers": [PREV]}
    store.record_heartbeat("node-a", meta={"code_sha": PREV + "9" * 28})
    ctx = Ctx(store, params)
    handle = rcf.submit(ctx, None)
    assert handle is not None and handle["phase"] == "confirm", ctx.failures
    assert "unbounced: node-a still at the previous prod sha" in handle["evidence"]
    assert checkout["argv"][-1][:4] == [str(script), "deploy", "--confirm-runtime", SHA]
    _exit(checkout, 0, "confirmed\n")
    assert rcf.poll(ctx, handle) is False
    _exit(checkout, 0, "closed\n")
    assert rcf.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    summary = [t for k, t in ctx.chunks if k == "job_summary"][0]
    assert "unbounced: node-a" in summary


def test_release_deploy_poll_records_the_bounce_scope(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The classifier's verdict is read from the deploy log (widest scope
    any host reported) and stamped with the previous prod sha on the plan
    root; no classifier line records nothing."""
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    mint = _cut(store, host="node-a", checkout=str(checkout["root"]))
    ctx, handle = _deploy_handle(store, mint)
    log = _scope_line("none") + _scope_line("web")
    _exit(checkout, 0, f"RELEASE_DEPLOYED: r7 {SHA} {PREV}\n{log}")
    assert rd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures
    rel = _meta(store, mint.root_id)["release"]
    assert rel["deploy_scope"] == {"scope": "web", "prev": PREV, "workers": [PREV]}
    assert rel["rN"] == "r7" and rel["sha"] == SHA  # the cut's facts survive
    assert ctx.stamped["release_deploy"]["scope"] == "web"
    assert any("bounce scope web recorded" in t for _k, t in ctx.chunks)


def test_consecutive_unbounced_deploys_keep_the_original_worker_sha(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A→B→C with none then web deploys: workers still run A, and C's
    deploy_scope accepts A as well as B; a full deploy resets the set."""
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    a, b = "a" * 12, "b" * 12

    def deploy(prev: str, scope: str) -> dict[str, Any]:
        mint = _cut(store, host="node-a", checkout=str(checkout["root"]))
        ctx, handle = _deploy_handle(store, mint)
        _exit(checkout, 0, f"RELEASE_DEPLOYED: r7 {SHA} {prev}\n{_scope_line(scope)}")
        assert rd.poll(ctx, handle) is True, ctx.failures
        rel = _meta(store, mint.root_id)["release"]
        # the live flow closes a deployed pass; the shared flight gate
        # refuses the next pass while an earlier one is still open
        _close(store, mint.root_id)
        return rel

    deploy(a, "none")
    rel = deploy(b, "web")
    assert rel["deploy_scope"]["workers"] == [b, a]
    assert rcf.unbounced_shas(rel) == [b, a]
    assert rcf.unbounced_shas(deploy(SHA2, "full")) == []
    assert deploy(SHA, "none")["deploy_scope"]["workers"] == [SHA]


def test_release_deploy_poll_without_a_scope_line_records_nothing(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_NODE", "node-a")
    mint = _cut(store, host="node-a", checkout=str(checkout["root"]))
    ctx, handle = _deploy_handle(store, mint)
    _exit(checkout, 0, f"RELEASE_DEPLOYED: r7 {SHA} {PREV}\n")
    assert rd.poll(ctx, handle) is True
    assert "deploy_scope" not in _meta(store, mint.root_id)["release"]


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("", None),
        ("bounce_scope=none changed_paths=3", "none"),
        ("a: bounce_scope=none\nb: bounce_scope=web", "web"),
        ("a: bounce_scope=web\nb: bounce_scope=full\nc: bounce_scope=none", "full"),
        ("precis_bounce_scope=nonexistent", None),
    ],
)
def test_parse_bounce_scope(text: str, want: str | None) -> None:
    assert rd.parse_bounce_scope(text) == want


def test_web_failure_during_the_restart_window_mints_no_attest_ask(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """td609348 review: a failed web probe while a worker still waits on
    its restart must NOT mint the ruling ask — its ``workers all at``
    head lies: a heartbeat predating the deploy finish attests nothing.
    The probe fails plainly and the tick's retry-cap mint files."""
    _round_script(checkout)
    mint, job_id, params = _walk_to_confirm(store, checkout, monkeypatch)
    _stale_beat(store, "node-a", SHA2, minutes=10)  # predates the deploy finish
    url = "https://health.example.invalid/healthz"
    psettings.set_setting(rcf.HEALTH_URL_KEY, url, store=store)
    monkeypatch.setattr(
        rcf,
        "_http_get",
        lambda _url: SimpleNamespace(status_code=503, headers={}),
    )
    launches = list(checkout["argv"])
    ctx = Ctx(store, params)
    assert rcf.submit(ctx, None) is None
    reason = ctx.failures[0]
    assert "probe failed" in reason and "web HTTP 503" in reason
    assert _asks_under(store, mint.root_id) == []  # no self-minted ruling ask
    assert checkout["argv"] == launches  # nothing launched

    # The failed job falls through to the tick's retry-cap mint, whose
    # context is the failure tail — never the "workers all at" claim.
    _fail_job(store, job_id, reason)
    res = pd.run_pass(store)
    assert res.asks == 1
    asks = _asks_under(store, mint.root_id)
    assert len(asks) == 1
    meta = _meta(store, asks[0])
    assert "web HTTP 503" in meta["ask"]["context"]
    assert "workers all at" not in meta["ask"]["context"]
    assert "confirmed" not in _meta(store, mint.root_id)["release"]


# ── the engine-review gate holds the deploy, not the cut (release train T4) ──
#
# Reto 2026-11-12: a release is cut once at origin/main's tip and no
# review holds the cut. ``release_deploy.validate_submit`` and ``submit``
# refuse while an engine land INSIDE the release — the cut's recorded
# range plus the commits on ``release/r<N>`` after it — has an open
# reviewer or a FIX whose fix is not on ``release/r<N>``; a land on main
# after the cut is the next release's. No asks are filed here.


def _reviewer(
    store: Store,
    from_id: int,
    *,
    status: str = "open",
    review: dict[str, Any] | None = None,
) -> int:
    meta: dict[str, Any] = {"generate": {"role": "reviewer", "from": f"td{from_id}"}}
    if review is not None:
        meta["review"] = review
    ref = store.insert_ref(
        kind="todo", slug=None, title=f"review td{from_id}", meta=meta
    )
    store.add_tag(
        ref.id, Tag.closed("STATUS", status), set_by="system", replace_prefix=True
    )
    return int(ref.id)


def _engine_land(
    store: Store, build_id: int, paths: list[str] | None, *, sha: str | None = None
) -> int:
    sha = sha or (f"{build_id:x}" + "f" * 40)[:40]  # a realistic, per-build sha
    meta: dict[str, Any] = {
        "job_type": "land_slice",
        "params": {"todo_id": build_id},
        "landed_sha": sha,  # only a SUCCEEDED land can block
    }
    if paths is not None:
        meta["engine_paths"] = paths
    ref = store.insert_ref(kind="job", slug=None, title="land_slice", meta=meta)
    # The gate's source of truth is the commit in the cut range; the
    # job is only its sha → todo lookup (gr597625).
    _GIT_LANDS.append(
        rc._rp._GitLand(
            sha=sha, subject="", committed_at=None, paths=tuple(paths or [])
        )
    )
    return int(ref.id)


def _fake_gh_api(
    monkeypatch: pytest.MonkeyPatch,
    *,
    compare: Any = None,
    main_sha: str = "5" * 40,
    gated_behind: tuple[str, ...] = (),
) -> None:
    """``release_cut``'s re-cut path reads GitHub through
    ``pr_class._get_json``: the compare against the scan's pin
    (td601005 — the compare's head is ``prod...<pin>``, no longer a
    ``prod...main`` literal). ``resolve_repo`` is stubbed to ``o/r`` so
    no checkout or setting is needed."""

    def get(url: str, params: dict[str, Any], headers: dict[str, str]) -> Any:
        if "/compare/prod..." in url:
            data: Any = compare or {
                "status": "ahead",
                "ahead_by": 1,
                "behind_by": 0,
                "commits": [{"sha": main_sha}],
            }
        elif "/compare/gated..." in url:
            # origin/gated sits ahead of every sha in ``gated_behind``.
            sha = url.rsplit("...", 1)[1]
            data = {"status": "behind" if sha in gated_behind else "ahead"}
        else:
            data = {}
        return SimpleNamespace(status_code=200, json=lambda: data)

    monkeypatch.setattr(P, "_http_get", get)
    monkeypatch.setattr(P, "resolve_repo", lambda *a, **k: "o/r")


def _release_target(store: Store, root: int, sha: str, upto: list[str]) -> None:
    """The ``meta.release_target`` ``release_poll`` stamps at mint
    (gr592271): the cut sha and the sha12s at-or-before it."""
    store.stamp_ref_meta(root, {"release_target": {"sha": sha, "upto": upto}})


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: execs scripts/ship")
def test_an_open_engine_reviewer_never_holds_a_cut(
    store: Store, checkout: dict[str, Any]
) -> None:
    """A pass minted without a recorded target cuts origin/main's tip
    whatever the gate says — the review holds the deploy instead."""
    mint = T.mint_release_pass(store)
    _engine_land(store, 42, ["scripts/ship"])
    _reviewer(store, 42)
    assert rc.validate_submit(store, params={"todo_id": mint.ids["cut"]}) is None
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    assert rc.submit(ctx, None) is not None and ctx.failures == []
    assert checkout["argv"] == [
        [str(checkout["root"] / "scripts" / "release"), "--cut-only"]
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: execs scripts/ship")
def test_non_engine_or_resolved_review_does_not_block_a_cut(
    store: Store, checkout: dict[str, Any]
) -> None:
    mint = T.mint_release_pass(store)
    _engine_land(store, 42, ["docs/a.md"])  # a non-engine diff
    _reviewer(store, 42)
    _engine_land(store, 43, ["scripts/ship"])
    _reviewer(store, 43, status="done", review={"verdict": "LAND"})
    assert rc.validate_submit(store, params={"todo_id": mint.ids["cut"]}) is None
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert handle is not None and checkout["argv"] != []


# ── the recorded cut target (gr592271) ─────────────────────────────
#
# A pass minted by the poll carries ``meta.release_target = {sha,
# upto}``: the cut runs ``--cut-only --sha <sha>``, the origin/main tip
# the poll pinned. A plan already cut (``meta.release`` set) cuts
# origin/main's tip: no review holds either.


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: execs scripts/ship")
def test_the_recorded_target_cuts_at_its_sha_despite_a_pending_review(
    store: Store, checkout: dict[str, Any]
) -> None:
    """gr592271: the pass recorded cut sha A; a newer engine land's open
    review does not hold the cut."""
    a, b = "a" * 40, "b" * 40
    mint = T.mint_release_pass(store, main_sha=a)
    _release_target(store, mint.root_id, a, [a[:12]])
    _engine_land(store, 42, ["scripts/ship"], sha=b)
    _reviewer(store, 42)
    assert rc.validate_submit(store, params={"todo_id": mint.ids["cut"]}) is None
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert ctx.failures == [] and handle is not None
    assert checkout["argv"] == [
        [str(checkout["root"] / "scripts" / "release"), "--cut-only", "--sha", a]
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: execs scripts/ship")
def test_a_cut_plan_cuts_the_tip_and_no_review_holds_it(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``release_cut`` on a plan already cut (``meta.release`` set)
    computes no reviewed head any more: it cuts origin/main's tip, a
    pending review on main notwithstanding (gr611217's tip rule)."""
    mint = _cut(store)
    _fake_gh_api(monkeypatch, main_sha=SHA2)
    _engine_land(store, 42, ["scripts/ship"], sha=SHA2)
    _reviewer(store, 42)
    assert rc.validate_submit(store, params={"todo_id": mint.ids["cut"]}) is None
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert ctx.failures == [] and handle is not None
    assert checkout["argv"] == [
        [str(checkout["root"] / "scripts" / "release"), "--cut-only"]
    ]
    assert "cut_hold" not in _meta(store, mint.root_id)


def _approved_cut(store: Store) -> T.PlanMint:
    """r7 cut at SHA over RNG, its approval answered ``deploy r7``."""
    mint = _cut(store)
    _comment(store, mint.ids["approval"], "answer: deploy r7")
    return mint


def _in_release(sha: str, paths: list[str], subject: str = "") -> None:
    """A commit inside the release: in the cut's range, or on
    ``release/r<N>`` after the cut."""
    _REL_LANDS.append(
        rc._rp._GitLand(sha=sha, subject=subject, committed_at=None, paths=tuple(paths))
    )


def test_an_unreviewed_land_after_the_cut_does_not_hold_the_deploy(
    store: Store,
) -> None:
    """Release train T4: an engine land on main after r7's cut belongs to
    the next release — its open review holds nothing of r7, whose own
    land is reviewed; the main gate still reads it pending."""
    mint = _approved_cut(store)
    inside, after = "a" * 40, "b" * 40
    _engine_land(store, 42, ["scripts/ship"], sha=inside)
    _reviewer(store, 42, status="done", review={"verdict": "LAND"})
    _in_release(inside, ["scripts/ship"])
    _engine_land(store, 43, ["scripts/ship"], sha=after)  # on main only
    rid = _reviewer(store, 43)
    assert rc._rp.deploy_review_blockers(store, mint.ids["deploy"]) == []
    assert rd.validate_submit(store, params={"todo_id": mint.ids["deploy"]}) is None
    lines, _notes = rc._rp.engine_review_blockers(store)
    assert any(f"td{rid}" in ln and "td43" in ln for ln in lines)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: execs scripts/ship")
def test_an_unreviewed_land_inside_the_range_holds_the_deploy_not_the_cut(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Release train T4: the land inside the recorded window used to
    hold the cut; now the cut launches and the deploy waits on the
    review, until it closes LAND."""
    _fake_gh_api(monkeypatch)
    a = "a" * 40
    mint = T.mint_release_pass(store, main_sha=a)
    _release_target(store, mint.root_id, a, [a[:12]])
    _engine_land(store, 42, ["scripts/ship"], sha=a)
    rid = _reviewer(store, 42)
    assert rc.validate_submit(store, params={"todo_id": mint.ids["cut"]}) is None
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    assert rc.submit(ctx, None) is not None and ctx.failures == []
    assert checkout["argv"][-1][1:] == ["--cut-only", "--sha", a]

    R.record_cut(store, mint.ids["cut"], "r7", a, f"{PREV}..{a[:12]}", repo="o/r")
    _in_release(a, ["scripts/ship"])
    monkeypatch.setattr(
        cvp, "fetch_head", lambda repo, branch: a
    )  # the cut is the head
    _comment(store, mint.ids["approval"], "answer: deploy r7")
    refusal = rd.validate_submit(store, params={"todo_id": mint.ids["deploy"]})
    assert refusal is not None and "r7 waits on its engine reviews" in refusal
    assert f"td{rid}" in refusal and "td42" in refusal
    dctx = Ctx(store, {"todo_id": mint.ids["deploy"]})
    assert rd.submit(dctx, None) is None
    assert dctx.failures and f"td{rid}" in dctx.failures[0]
    assert len(checkout["argv"]) == 1  # no deploy launched

    store.stamp_ref_meta(rid, {"review": {"verdict": "LAND"}})
    _close(store, rid)
    assert rd.validate_submit(store, params={"todo_id": mint.ids["deploy"]}) is None


def test_a_fix_verdict_inside_the_range_holds_the_deploy_until_its_fix_is_on_the_branch(
    store: Store,
) -> None:
    """Release train T4: a FIX on a land inside r7 holds r7's deploy
    while the fix is unlanded, and still while its ``landed:`` sha is
    only on main — the fix must land on ``release/r7``."""
    mint = _approved_cut(store)
    deploy = mint.ids["deploy"]
    a, fix_sha = "a" * 40, "f" * 40
    _engine_land(store, 42, ["scripts/ship"], sha=a)
    _in_release(a, ["scripts/ship"])
    fix = int(store.insert_ref(kind="todo", slug=None, title="the fix", meta=None).id)
    rid = _reviewer(store, 42, status="done", review={"verdict": "FIX", "task": fix})
    held = rc._rp.deploy_review_blockers(store, deploy)
    assert any(f"td{rid}" in ln and f"td{fix}" in ln for ln in held), held
    assert rd.validate_submit(store, params={"todo_id": deploy}) is not None

    _comment(store, fix, f"landed: {fix_sha} — fix")
    _GIT_LANDS.append(
        rc._rp._GitLand(sha=fix_sha, subject="", committed_at=None, paths=("docs/a",))
    )
    [line] = rc._rp.deploy_review_blockers(store, deploy)
    assert "td42" in line and fix_sha[:12] in line and "release/r7" in line
    refusal = rd.validate_submit(store, params={"todo_id": deploy})
    assert refusal is not None and "not on release/r7" in refusal

    _in_release(fix_sha, ["docs/a"])
    assert rc._rp.deploy_review_blockers(store, deploy) == []
    assert rd.validate_submit(store, params={"todo_id": deploy}) is None


def test_the_deploy_hold_fails_closed_on_an_unreadable_scope(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    mint = _approved_cut(store)

    def boom(rel: dict[str, Any]) -> list[Any]:
        raise RuntimeError("git fetch origin release/r7: no such ref")

    monkeypatch.setattr(rc._rp, "_release_lands", boom)
    refusal = rd.validate_submit(store, params={"todo_id": mint.ids["deploy"]})
    assert refusal is not None and "fail closed" in refusal


def test_the_release_scope_is_the_cut_range_plus_the_branch_after_the_cut(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``release_poll._release_lands`` fetches the release branch into its
    remote-tracking ref and reads two first-parent logs: the cut's
    recorded range, then the branch past the cut sha — main's commits
    after the cut are in neither."""
    assert _REAL_RELEASE_LANDS is not None
    branch = "refs/remotes/origin/release/r7"
    logs = {
        RNG: f"\x00{'1' * 40}\x1f1700000000\x1fthe cut's land\n\nscripts/ship\n",
        f"{SHA}..{branch}": f"\x00{'2' * 40}\x1f1700000100\x1ffix (td9)\n\nsrc/x.py\n",
    }
    calls: list[list[str]] = []

    def git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        out = logs[args[args.index("log") + 1]] if "log" in args else ""
        return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

    monkeypatch.setattr(rs, "slice_root", lambda: tmp_path)
    monkeypatch.setattr(rs, "_git", git)
    lands = _REAL_RELEASE_LANDS({"rN": "r7", "sha": SHA, "range": RNG})
    assert [(x.sha, x.paths) for x in lands] == [
        ("1" * 40, ("scripts/ship",)),
        ("2" * 40, ("src/x.py",)),
    ]
    fetches = [c for c in calls if "fetch" in c]
    assert [c[c.index("origin") + 1 :] for c in fetches] == [
        ["main", "prod"],
        [f"+refs/heads/release/r7:{branch}"],
    ]
    assert [c[c.index("log") + 1] for c in calls if "log" in c] == list(logs)
    with pytest.raises(RuntimeError):
        _REAL_RELEASE_LANDS({"rN": "r7", "sha": SHA, "range": R.PENDING_RANGE})


def test_a_deleted_branch_of_a_merged_release_closes_its_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """gr826449: r7 shipped and merged back, then its branch was deleted
    from origin — normal, not a fault. The branch fetch fails, every sha
    the record names is on origin/main, and the gate's scope is empty:
    no fail-closed raise, no log scan."""
    assert _REAL_RELEASE_LANDS is not None
    calls: list[list[str]] = []

    def git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if "fetch" in args and any("release/r7" in a for a in args):
            return subprocess.CompletedProcess(
                args, 128, stdout="", stderr="fatal: couldn't find remote ref"
            )
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(rs, "slice_root", lambda: tmp_path)
    monkeypatch.setattr(rs, "_git", git)
    shipped = {"confirmed": {"sha": SHA, "at": "t", "evidence": "e"}}
    rel = {"rN": "r7", "sha": SHA, "range": RNG}
    with pytest.raises(RuntimeError, match="git fetch origin release/r7"):
        _REAL_RELEASE_LANDS(rel)  # merged on main but not shipped: in flight
    assert _REAL_RELEASE_LANDS({**rel, **shipped}) == []
    assert [c[c.index("--is-ancestor") + 1] for c in calls if "merge-base" in c] == [
        SHA
    ]
    assert not any("log" in c for c in calls)


def test_a_deleted_branch_with_the_release_off_main_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """gr826449's other half: the branch is gone and the release's
    restamped head is NOT on main — an in-flight release's branch lost
    mid-flight is a real fault, so the gate still fails closed on the
    fetch error even though the cut itself is on main."""
    assert _REAL_RELEASE_LANDS is not None
    head = "cafe" + "3" * 36

    def git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        if "fetch" in args and any("release/r7" in a for a in args):
            return subprocess.CompletedProcess(
                args, 128, stdout="", stderr="fatal: couldn't find remote ref"
            )
        if "merge-base" in args:
            rc_ = 0 if args[args.index("--is-ancestor") + 1] == SHA else 1
            return subprocess.CompletedProcess(args, rc_, stdout="", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(rs, "slice_root", lambda: tmp_path)
    monkeypatch.setattr(rs, "_git", git)
    with pytest.raises(RuntimeError, match="git fetch origin release/r7"):
        _REAL_RELEASE_LANDS(
            {
                "rN": "r7",
                "sha": head,
                "range": f"{PREV}..{head[:12]}",
                "cut_sha": SHA,
                "cut_range": RNG,
            }
        )


def test_a_confirmed_but_unmerged_release_with_a_missing_branch_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """gr826449 review: runtime confirmation alone does not close the
    gate — release_confirm can confirm after the merge-back wait expires
    with the head still off main. A missing branch then is a real fault."""
    assert _REAL_RELEASE_LANDS is not None

    def git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        if "fetch" in args and any("release/r7" in a for a in args):
            return subprocess.CompletedProcess(
                args, 128, stdout="", stderr="fatal: couldn't find remote ref"
            )
        rc_ = 1 if "merge-base" in args else 0
        return subprocess.CompletedProcess(args, rc_, stdout="", stderr="")

    monkeypatch.setattr(rs, "slice_root", lambda: tmp_path)
    monkeypatch.setattr(rs, "_git", git)
    rel = {
        "rN": "r7",
        "sha": SHA,
        "range": RNG,
        "confirmed": {"sha": SHA, "at": "t", "evidence": "e"},
    }
    with pytest.raises(RuntimeError, match="git fetch origin release/r7"):
        _REAL_RELEASE_LANDS(rel)


def _gone_branch_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Origin has no ``release/r7``; every other git call succeeds (every
    sha is an ancestor of origin/main)."""
    if "fetch" in args and any("release/r7" in a for a in args):
        return subprocess.CompletedProcess(
            args, 128, stdout="", stderr="fatal: couldn't find remote ref"
        )
    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


def test_an_approved_unshipped_cut_with_a_missing_branch_still_blocks(
    store: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """gr826449 review: a fresh cut already points at main, so a deleted
    branch (or a fetch outage) before the deploy must not pass the
    engine review — the release is in flight, its branch is a real
    fault, and the hold fails closed."""
    mint = _approved_cut(store)
    assert _REAL_RELEASE_LANDS is not None
    monkeypatch.setattr(rc._rp, "_release_lands", _REAL_RELEASE_LANDS)
    monkeypatch.setattr(rs, "slice_root", lambda: tmp_path)
    monkeypatch.setattr(rs, "_git", _gone_branch_git)
    blockers = rc._rp.deploy_review_blockers(store, mint.ids["deploy"])
    assert blockers and "release/r7" in blockers[0]
    assert rd.validate_submit(store, params={"todo_id": mint.ids["deploy"]}) is not None


def test_a_shipped_merged_release_with_its_branch_deleted_holds_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """gr826449 at the gate's seam: the release shipped (runtime
    confirmed) and merged back, its branch is gone — the hold reads it
    on main and holds nothing, and the poll no longer mints reviewers
    for its scope."""
    mint = _approved_cut(store)
    rel = R.release_of(store, mint.ids["deploy"])
    assert rel is not None
    store.stamp_ref_meta(
        mint.root_id,
        {"release": {**rel, "confirmed": {"sha": SHA, "at": "t", "evidence": "e"}}},
    )
    assert _REAL_RELEASE_LANDS is not None
    monkeypatch.setattr(rc._rp, "_release_lands", _REAL_RELEASE_LANDS)
    monkeypatch.setattr(rs, "slice_root", lambda: tmp_path)
    monkeypatch.setattr(rs, "_git", _gone_branch_git)
    assert rc._rp.deploy_review_blockers(store, mint.ids["deploy"]) == []
    assert rd.validate_submit(store, params={"todo_id": mint.ids["deploy"]}) is None

    scopes: list[object] = []

    def verdicts(
        _store: Any, *, rel: Any = None, **_kw: Any
    ) -> tuple[list[Any], list[str], None, str, list[str]]:
        scopes.append(rel)
        return [], [], None, "", []

    monkeypatch.setattr(rc._rp, "_engine_verdicts", verdicts)
    rc._rp._mint_reviewers_only(
        store,
        rc._rp.PollResult(dry_run=True),
        now=datetime.now(UTC),
        dry_run=True,
        rel=R.release_of(store, mint.ids["deploy"]),
    )
    assert len(scopes) == 2 and scopes[0] is None  # the gate itself closes it


def test_a_restamped_release_scope_is_still_the_cut_range_plus_the_branch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T1 + T4: after a fix round's restamp ``meta.release.sha``/``range``
    name the release head; the deploy gate's scope stays the CUT's range
    plus every branch commit after the cut — the restamped fixes in it."""
    assert _REAL_RELEASE_LANDS is not None
    branch = "refs/remotes/origin/release/r7"
    seen: list[str] = []

    def git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        if "log" in args:
            seen.append(args[args.index("log") + 1])
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(rs, "slice_root", lambda: tmp_path)
    monkeypatch.setattr(rs, "_git", git)
    head = "cafe" + "3" * 36
    _REAL_RELEASE_LANDS(
        {
            "rN": "r7",
            "sha": head,
            "range": f"{PREV}..{head[:12]}",
            "cut_sha": SHA,
            "cut_range": RNG,
        }
    )
    assert seen == [RNG, f"{SHA}..{branch}"]


def test_red_cut_fixed_on_the_branch_deploys_only_after_the_releases_own_reviews(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T1 + T4 end to end: red cut -> two fixes land on release/r7 ->
    restamp -> green head -> the approval opens, and the deploy then
    waits on the reviews of lands INSIDE the release (the cut's land and
    an engine fix on the branch), never on a land on main after the cut;
    a FIX inside the range holds until its fix's ``landed:`` sha is on
    release/r7."""
    mint, it = _red_iteration(store)
    _two_fixes_land_and_restamp(store, mint, it, monkeypatch)
    job, _ = _only_job(store, it["poll"])
    R.record_ci_verdict(store, SHA3, RNG3, "green", "41")
    _succeed(store, job)
    pd.run_pass(store)
    pd.run_pass(store)
    assert _status(store, mint.ids["loop"]) == "done"
    _comment(store, mint.ids["approval"], "answer: deploy r7")
    deploy = mint.ids["deploy"]

    cut_land, branch_fix, main_after, fix_sha = "a" * 40, "c" * 40, "b" * 40, SHA3
    _engine_land(store, 42, ["scripts/ship"], sha=cut_land)
    _in_release(cut_land, ["scripts/ship"])
    _engine_land(store, 44, ["scripts/ship"], sha=branch_fix)  # a fix on r7
    _in_release(branch_fix, ["scripts/ship"])
    branch_rid = _reviewer(store, 44)
    _engine_land(store, 43, ["scripts/ship"], sha=main_after)  # main, after the cut
    main_rid = _reviewer(store, 43)
    fix = int(store.insert_ref(kind="todo", slug=None, title="the fix", meta=None).id)
    cut_rid = _reviewer(
        store, 42, status="done", review={"verdict": "FIX", "task": fix}
    )

    held = rc._rp.deploy_review_blockers(store, deploy)
    assert any(f"td{branch_rid}" in ln for ln in held), held
    assert any(f"td{cut_rid}" in ln and f"td{fix}" in ln for ln in held), held
    assert not any(f"td{main_rid}" in ln or "td43" in ln for ln in held), held
    assert rd.validate_submit(store, params={"todo_id": deploy}) is not None

    # The branch fix's review lands; the FIX's own fix lands on release/r7
    # (the restamped head) — the deploy is free, the main land still open.
    store.stamp_ref_meta(branch_rid, {"review": {"verdict": "LAND"}})
    _close(store, branch_rid)
    _comment(store, fix, f"landed: {fix_sha} — fix")
    held = rc._rp.deploy_review_blockers(store, deploy)
    assert any(fix_sha[:12] in ln and "release/r7" in ln for ln in held), held
    _in_release(fix_sha, ["src/precis/x.py"])
    assert rc._rp.deploy_review_blockers(store, deploy) == []
    assert rd.validate_submit(store, params={"todo_id": deploy}) is None
    assert _status(store, main_rid) == "open"


# ── cut refusals are classified, not retried into an ask ─────────────

_TIP_LINE = (
    "scripts/round: cut refused — the next release cuts at origin/main "
    "(a1b2c3d4e), not 9f8e7d6c5"
)
_BRANCH_LINE = (
    "scripts/round: cut refused — release branch release/r262 exists on origin "
    "— one open release at a time"
)
_GATED_LINE = (
    "scripts/round: cut refused — origin/gated cannot fast-forward to the cut SHA "
    "— choose a compatible green main SHA"
)
_UNCLASSIFIED_LINE = (
    "scripts/round: cut refused — migration number collision in the cut tree "
    "(renumber the unshipped one on main first):"
)


@pytest.mark.parametrize(
    ("code", "out", "cls", "line", "free"),
    [
        (1, f"noise\n{_TIP_LINE}\n", "tip-only", _TIP_LINE, True),
        (1, f"{_GATED_LINE}\n", "gated-behind", _GATED_LINE, True),
        (1, f"{_BRANCH_LINE}\n", "in-flight", _BRANCH_LINE, True),
        (
            0,
            "release in flight: release/r262\n9f8e7d6c5 rides the next cut\n",
            "in-flight",
            "release in flight: release/r262",
            True,
        ),
        (
            1,
            "holding: cut abc sits below origin/main: td9 pending\n",
            "holding",
            "holding: cut abc sits below origin/main: td9 pending",
            True,
        ),
        (
            1,
            f"{_UNCLASSIFIED_LINE}\n  0001 a\n",
            "unclassified",
            _UNCLASSIFIED_LINE,
            False,
        ),
        (
            1,
            "scripts/release: cannot read origin's branches\n",
            "unclassified",
            "scripts/release: cannot read origin's branches",
            False,
        ),
        # gr620480: the LAST refusal-shaped line classes the refusal —
        # scripts/release's lost-race "exists on origin" echo before a
        # retry must not class the later, different refusal as in-flight.
        (
            1,
            f"scripts/release: release branch release/r262 exists on origin\n"
            f"{_UNCLASSIFIED_LINE}\n",
            "unclassified",
            _UNCLASSIFIED_LINE,
            False,
        ),
        (1, f"{_BRANCH_LINE}\n{_TIP_LINE}\n", "tip-only", _TIP_LINE, True),
        (1, f"{_TIP_LINE}\n{_BRANCH_LINE}\n", "in-flight", _BRANCH_LINE, True),
    ],
)
def test_release_cut_classifies_a_refusal(
    store: Store,
    checkout: dict[str, Any],
    code: int,
    out: str,
    cls: str,
    line: str,
    free: bool,
) -> None:
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    _exit(checkout, code, out)
    assert rc.poll(ctx, handle) is True
    assert ctx.status is None and len(ctx.failures) == 1
    assert ctx.stamped["cut_refusal"] == {"class": cls, "line": line}
    assert f"refusal ({cls}): {line}" in ctx.failures[0]
    assert ("job_summary", f"release_cut: cut refused ({cls}): {line}") in ctx.chunks
    assert (ctx.stamped.get("attempt_free") == f"cut-{cls}") is free
    # A wait records the hold on the plan root; the unclassified refusal
    # leaves the retry cap (and its ask) as it was.
    assert ("cut_hold" in _meta(store, mint.root_id)) is free


def test_a_tip_line_naming_the_same_sha_is_not_below_the_tip(
    store: Store, checkout: dict[str, Any]
) -> None:
    line = "scripts/round: cut refused — the next release cuts at origin/main (abc1234), not abc1234"
    mint = T.mint_release_pass(store)
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    _exit(checkout, 1, line + "\n")
    assert rc.poll(ctx, handle) is True
    assert ctx.stamped["cut_refusal"]["class"] == "tip-only"
    assert "attempt_free" not in ctx.stamped
    assert "cut_hold" not in _meta(store, mint.root_id)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: execs scripts/ship")
def test_a_tip_only_refusal_cuts_the_tip_next_tick(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recorded target A sits below the tip B: the cut is refused
    tip-only, the job burns no attempt, and the next tick cuts
    origin/main's tip — B's open review holds nothing (release train
    T4). A successful cut clears the hold and the marker."""
    a, b = "a" * 40, "b" * 40
    mint = T.mint_release_pass(store, main_sha=a)
    _release_target(store, mint.root_id, a, [a[:12]])
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    assert checkout["argv"][-1][1:] == ["--cut-only", "--sha", a]
    _exit(checkout, 1, _TIP_LINE + "\n")
    assert rc.poll(ctx, handle) is True
    assert ctx.stamped["attempt_free"] == "cut-tip-only"
    assert _meta(store, mint.root_id)["cut_hold"]["lines"] == [_TIP_LINE]

    _engine_land(store, 43, ["scripts/ship"], sha=b)
    _reviewer(store, 43)
    assert rc.validate_submit(store, params={"todo_id": mint.ids["cut"]}) is None
    ctx2 = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle2 = rc.submit(ctx2, None)
    assert handle2 is not None
    assert checkout["argv"][-1][1:] == ["--cut-only"]
    # The hold keeps its clock while the cut runs; a successful cut clears it.
    assert _meta(store, mint.root_id)["cut_hold"]["since"]
    _exit(checkout, 0, _cut_log())
    assert rc.poll(ctx2, handle2) is True
    meta = _meta(store, mint.root_id)
    assert not meta.get("cut_hold") and not meta.get("cut_retarget")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: execs scripts/ship")
def test_a_recorded_target_behind_gated_is_dropped_for_the_tip(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later --remote land moved origin/gated past the pass's recorded
    target A: the first cut drops A before any launch and cuts
    origin/main's tip — the refusal cannot happen, and B's open review
    holds nothing."""
    a, b = "a" * 40, "b" * 40
    mint = T.mint_release_pass(store, main_sha=a)
    _release_target(store, mint.root_id, a, [a[:12]])
    _fake_gh_api(monkeypatch, gated_behind=(a,))
    _engine_land(store, 43, ["scripts/ship"], sha=b)
    _reviewer(store, 43)
    assert rc.validate_submit(store, params={"todo_id": mint.ids["cut"]}) is None
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    assert rc.submit(ctx, None) is not None
    assert checkout["argv"][-1][1:] == ["--cut-only"]
    assert _meta(store, mint.root_id)["release_target"]["vs_gated"] == "behind"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: execs scripts/ship")
def test_the_first_cut_gated_check_runs_once_not_per_tick(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr620480: the recorded target's compare/gated verdict is cached on
    ``meta.release_target.vs_gated`` — a first-cut validate tick does not
    spend the shared unauthenticated api.github.com budget."""
    a = "a" * 40
    mint = T.mint_release_pass(store, main_sha=a)
    _release_target(store, mint.root_id, a, [a[:12]])
    gated_calls: list[str] = []

    def get(url: str, params: dict[str, Any], headers: dict[str, str]) -> Any:
        if "/compare/gated..." in url:
            gated_calls.append(url)
            data: Any = {"status": "ahead"}
        else:
            data = {}
        return SimpleNamespace(status_code=200, json=lambda: data)

    monkeypatch.setattr(P, "_http_get", get)
    monkeypatch.setattr(P, "resolve_repo", lambda *a, **k: "o/r")
    assert rc.validate_submit(store, params={"todo_id": mint.ids["cut"]}) is None
    assert rc.validate_submit(store, params={"todo_id": mint.ids["cut"]}) is None
    assert rc.submit(Ctx(store, {"todo_id": mint.ids["cut"]}), None) is not None
    assert len(gated_calls) == 1
    assert _meta(store, mint.root_id)["release_target"]["vs_gated"] == "ahead"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: execs scripts/ship")
def test_a_gated_behind_refusal_retargets_the_next_tick(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The up-front check could not read GitHub, so the cut launched at A
    and the script refused ``origin/gated cannot fast-forward``: the job
    burns no attempt, marks the plan root, and the next tick cuts
    origin/main's tip."""
    a = "a" * 40
    mint = T.mint_release_pass(store, main_sha=a)
    _release_target(store, mint.root_id, a, [a[:12]])
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)  # no repo resolves: the check fails open
    assert checkout["argv"][-1][1:] == ["--cut-only", "--sha", a]
    _exit(checkout, 1, _GATED_LINE + "\n")
    assert rc.poll(ctx, handle) is True
    assert ctx.stamped["attempt_free"] == "cut-gated-behind"
    assert _meta(store, mint.root_id)["cut_retarget"]["class"] == "gated-behind"

    ctx2 = Ctx(store, {"todo_id": mint.ids["cut"]})
    assert rc.submit(ctx2, None) is not None
    assert checkout["argv"][-1][1:] == ["--cut-only"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: execs scripts/ship")
def test_an_in_flight_first_cut_is_paced_to_one_job_per_ten_minutes(
    store: Store, checkout: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release in flight elsewhere refuses the cut attempt-free, and
    the marker paces the retries: validate refuses (no job minted) for
    ten minutes after the refusal, then lets one tip cut through."""
    a = "a" * 40
    t0 = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    clock = {"now": t0}
    monkeypatch.setattr(rc, "_now", lambda: clock["now"])
    mint = T.mint_release_pass(store, main_sha=a)
    _release_target(store, mint.root_id, a, [a[:12]])
    ctx = Ctx(store, {"todo_id": mint.ids["cut"]})
    handle = rc.submit(ctx, None)
    _exit(checkout, 0, "release in flight: release/r262\n")
    assert rc.poll(ctx, handle) is True
    mark = _meta(store, mint.root_id)["cut_retarget"]
    assert mark["class"] == "in-flight" and mark["pace_until"] == "2026-11-10T12:10:00Z"

    launches = len(checkout["argv"])
    for minutes in (1, 9):  # inside the window: ticks skip, nothing launches
        clock["now"] = t0 + timedelta(minutes=minutes)
        refusal = rc.validate_submit(store, params={"todo_id": mint.ids["cut"]})
        assert refusal is not None and rc.HOLD_PREFIX in refusal
        assert "release in flight" in refusal and "12:10:00Z" in refusal
        ctx_in = Ctx(store, {"todo_id": mint.ids["cut"]})
        assert rc.submit(ctx_in, None) is None
        assert ctx_in.stamped["attempt_free"] == "cut-hold"
    assert len(checkout["argv"]) == launches
    clock["now"] = t0 + timedelta(minutes=10)
    assert rc.validate_submit(store, params={"todo_id": mint.ids["cut"]}) is None
    assert rc.submit(Ctx(store, {"todo_id": mint.ids["cut"]}), None) is not None
    assert len(checkout["argv"]) == launches + 1
    assert checkout["argv"][-1][1:] == ["--cut-only"]


_PARTLY_PARSED_RED = (
    "== test-linux (3.13, 1) ==\n"
    "  FAILED tests/test_alpha.py::test_one - assert 1 == 2\n"
    "  ===== 1 failed, 40 passed in 3.00s =====\n"
    "== test-linux (3.13, 2) ==\n"
    "  failed ids (3):\n"
    "    tests/test_beta.py::test_a\n"
    "    tests/test_beta.py::test_b\n"
    "    … +1 more\n"
    "  FAILED tests/test_beta.py::test_a - boom\n"
    "  ===== 3 failed, 10 passed in 2.00s =====\n"
    "== test-linux (3.13, 3) ==\n"
    "  FAILED tests/test_gamma.py::test_g - assert 0\n"
    "  ===== 1 failed in 1.00s =====\n"
)


def test_clusters_of_adds_one_catch_all_per_flagged_section() -> None:
    """gr681901: a digest that could not parse everything still clusters
    the ids it did parse and adds one catch-all (no ids) per flagged
    section, keyed by its job name; a clean section gets none."""
    failures, problems = _waiver.parse_failures(_PARTLY_PARSED_RED)
    assert problems  # the premise: the old code collapsed to no clusters
    clusters, catch = crd._clusters_of(_PARTLY_PARSED_RED, failures, problems, "31")
    assert catch.keys() == {"job test-linux (3.13, 2)"}
    assert "id list truncated (+1 more)" in catch["job test-linux (3.13, 2)"]
    assert clusters[-1] == ("job test-linux (3.13, 2)", [])
    id_clusters = dict(clusters[:-1])
    assert set(id_clusters) == {
        "tests/test_alpha.py",
        "tests/test_beta.py",
        "tests/test_gamma.py",
    }
    assert id_clusters["tests/test_beta.py"] == [
        "tests/test_beta.py::test_a",
        "tests/test_beta.py::test_b",
    ]


def test_clusters_of_folds_an_unowned_problem_into_a_run_catch_all() -> None:
    """A problem no section owns (a collection error) is one catch-all
    named for the run, after the section catch-alls."""
    text = (
        "== test-linux ==\n"
        "  FAILED tests/test_alpha.py::test_one - boom\n"
        "  ===== 1 failed in 1.00s =====\n"
    )
    failures, problems = _waiver.parse_failures(
        text, {"x": ["Interrupted: 1 error during collection"]}
    )
    assert problems == ["a collection error or an interrupted session"]
    clusters, catch = crd._clusters_of(text, failures, problems, "31")
    assert catch == {"run 31": problems[0]}
    assert clusters == [
        ("tests/test_alpha.py", ["tests/test_alpha.py::test_one"]),
        ("run 31", []),
    ]


def test_clusters_of_fully_parsed_digest_is_unchanged() -> None:
    """No problem: exactly :func:`cluster_failures`, no catch-all."""
    failures, problems = _waiver.parse_failures(_TWO_FILE_RED)
    assert problems == []
    clusters, catch = crd._clusters_of(_TWO_FILE_RED, failures, problems, "31")
    assert catch == {}
    assert clusters == crd.cluster_failures(failures)


def test_clusters_of_nothing_parsed_keeps_the_single_fallback() -> None:
    """Problems but not one parsed id: no clusters, so the caller keeps
    its one whole-digest brief."""
    text = "== test-linux ==\n  (no signal lines — last 1 of 1 lines)\n  noise\n"
    failures, problems = _waiver.parse_failures(text)
    assert failures == {} and problems
    assert crd._clusters_of(text, failures, problems, "31") == ([], {})


def test_clusters_of_keeps_the_cluster_cap() -> None:
    """Catch-alls and id clusters together stay within ``_CLUSTER_CAP``:
    excess catch-alls fold into one, the id clusters keep a slot."""
    n = crd._CLUSTER_CAP + 3
    text = "".join(
        f"== job{i} ==\n  FAILED tests/test_f{i}.py::t - boom\n" for i in range(n)
    )
    failures, problems = _waiver.parse_failures(text)
    assert len(problems) == n  # each section lacks its pytest count
    clusters, catch = crd._clusters_of(text, failures, problems, "31")
    assert len(clusters) == crd._CLUSTER_CAP
    assert len(catch) == crd._CLUSTER_CAP - 1
    assert any(ids for _key, ids in clusters)
    assert any(key.endswith(" more") for key in catch)
    # Every parsed id still belongs to some cluster.
    assert sorted(t for _k, ids in clusters for t in ids) == sorted(failures)


def test_partly_parsed_red_mints_a_fixer_per_cluster_and_a_catch_all(
    store: Store, checkout: dict[str, Any]
) -> None:
    """gr681901 (release r332: one fixer for 2 of 9 red shards): a red
    whose id list is truncated still splits — one fixer per parsed id
    cluster plus a catch-all fixer for the flagged shard whose brief says
    the id list is incomplete, names the problem and sends it to the run."""
    mint = _cut(store)
    R.record_ci_verdict(store, SHA, RNG, "red", "31")
    it = T.mint_body(store, mint.ids["loop"], "release-fix", iteration=1).ids
    _ci_failed_script(checkout)
    ctx = Ctx(store, {"todo_id": it["digest"]})
    handle = crd.submit(ctx, None)
    _exit(checkout, 0, _PARTLY_PARSED_RED)
    assert crd.poll(ctx, handle) is True
    assert ctx.status == "succeeded", ctx.failures

    fixes = sorted(
        tid
        for tid in _children(store, mint.ids["loop"])
        if _meta(store, tid).get("op") == "run_slice"
    )
    assert len(fixes) == 4 and fixes[0] == it["fix"]  # 3 id clusters + 1 catch-all
    assert _blockers(store, it["restamp"]) == set(fixes)
    briefs = [_todo_comments(store, tid)[0] for tid in fixes]
    [catch_brief] = [b for b in briefs if ": job test-linux (3.13, 2) —" in b]
    assert "id list is incomplete" in catch_brief
    assert "id list truncated (+1 more)" in catch_brief
    assert "read this section's log in the check.yml run" in catch_brief
    assert "fix only these failing ids" not in catch_brief
    assert sum("fix only these failing ids" in b for b in briefs) == 3
    for b in briefs:
        assert "/4:" in b and "lander lands it onto release/r7, never main" in b

    # A retried digest finds all four nodes and mints no fifth.
    ctx2 = Ctx(store, {"todo_id": it["digest"]})
    handle2 = crd.submit(ctx2, None)
    _exit(checkout, 0, _PARTLY_PARSED_RED)
    assert crd.poll(ctx2, handle2) is True
    assert ctx2.status == "succeeded", ctx2.failures
    assert (
        len(
            [
                t
                for t in _children(store, mint.ids["loop"])
                if _meta(store, t).get("op") == "run_slice"
            ]
        )
        == 4
    )


def test_a_run_catch_all_defers_section_failures_to_the_section_fixer(
    store: Store,
) -> None:
    """td730820: a digest with a section catch-all AND a run-wide one
    gives every unlisted failure exactly one owner — the section fixer
    owns every failure its section's log shows, the run-wide fixer only
    what no flagged section owns — so both fixers can no longer take the
    same unlisted failure."""
    failures, problems = _waiver.parse_failures(_PARTLY_PARSED_RED)
    assert problems and problems[0].startswith("job test-linux (3.13, 2): ")
    problems = [*problems, "a collection error or an interrupted session"]
    clusters, catch = crd._clusters_of(_PARTLY_PARSED_RED, failures, problems, "31")
    assert set(catch) == {"job test-linux (3.13, 2)", "run 31"}
    nodes = [
        int(store.insert_ref(kind="todo", slug=None, title=f"fix {i}", meta=None).id)
        for i in range(len(clusters))
    ]
    posted = crd._cluster_briefs(
        Ctx(store, {"todo_id": nodes[0]}),
        nodes[0],
        nodes,
        clusters,
        "head",
        "digest",
        catch_alls=catch,
    )
    by_key = {
        key: text for (_tid, text), (key, _ids) in zip(posted, clusters, strict=True)
    }
    section = by_key["job test-linux (3.13, 2)"]
    assert "read this section's log in the check.yml run" in section
    assert "another section's log shows" in section
    runwide = by_key["run 31"]
    assert "fix only failures no flagged section owns" in runwide
    assert "job test-linux (3.13, 2) (td" in runwide
    assert "yours is only what no section's log claims" in runwide


def test_release_pass_root_stamps_the_release_claim_band(store: Store) -> None:
    """gr698700: the pass root carries ``meta.claim_band = release`` next
    to its dispatch score, so the jobs minted under it claim in the
    release band, not as ``origin=background``."""
    mint = T.mint_release_pass(store)
    meta = _meta(store, mint.root_id)
    assert meta[_dscore.CLAIM_BAND_META_KEY] == _dscore.RELEASE_CLAIM_BAND == "release"
    assert meta[_dscore.SCORE_META_KEY] == _dscore.RELEASE_SCORE


def test_a_release_fix_node_dispatches_its_run_slice_in_the_release_band(
    store: Store,
) -> None:
    """gr698700: a fixer under a release pass (the iteration's own and a
    cluster sibling) gets its ``run_slice`` job minted with
    ``claim_band == "release"`` — ``plan_dispatch._mint_job`` reads the
    band off the pass root, ``run_slice._mint_land`` carries it onto the
    land from the job's own meta."""
    mint, it = _red_iteration(store)
    [extra] = T.mint_release_fix_clusters(
        store, it["digest"], it["fix"], ["tests/test_beta.py"]
    )
    pd.run_pass(store)
    job, _ = _only_job(store, it["digest"])
    _succeed(store, job)
    _close(store, it["digest"])
    pd.run_pass(store)
    for fix_id in (it["fix"], extra):
        _job, meta = _only_job(store, fix_id)
        assert meta["job_type"] == "run_slice"
        assert meta[_dscore.CLAIM_BAND_META_KEY] == _dscore.RELEASE_CLAIM_BAND
        assert meta["plan_root"] == mint.root_id


#: What every cluster brief of one red run repeats: the whole digest and
#: the changed-files table (``ci_red_digest._cluster_briefs``).
_RUN_DIGEST = (
    "== gate-fast (3.13, 5) ==\n"
    "  failed ids (2):\n"
    "    tests/test_alpha.py::test_one\n"
    "    tests/test_beta.py::test_two\n"
    "changed since the last green build:\n"
    "  src/precis/tools/core.py | 12 +++---"
)


def _sibling_fixers_one_building(store: Store) -> tuple[int, int]:
    """``(building, waiting)`` — two fix nodes of one digest, briefed the
    way the digest briefs clusters, both dispatched; the first one's
    ``run_slice`` is running."""
    _mint, it = _red_iteration(store)
    [extra] = T.mint_release_fix_clusters(
        store, it["digest"], it["fix"], ["tests/test_beta.py"]
    )
    pd.run_pass(store)
    job, _ = _only_job(store, it["digest"])
    _succeed(store, job)
    _close(store, it["digest"])
    clusters = ((it["fix"], "tests/test_alpha.py"), (extra, "tests/test_beta.py"))
    for i, (fix_id, key) in enumerate(clusters, start=1):
        other, other_key = clusters[2 - i]
        _comment(
            store,
            fix_id,
            f"brief: release r7 is red at {SHA[:9]} (range {RNG}), check.yml run 31\n"
            f"cluster {i}/2: {key} — fix only these failing ids: {key}::test. "
            "The other clusters are fixed in parallel by their own nodes — "
            f"{crd.OTHER_CLUSTERS_MARKER} {other_key} (td{other}).\n{_RUN_DIGEST}",
        )
    pd.run_pass(store)
    building, _ = _only_job(store, it["fix"])
    store.add_tag(
        building, Tag.closed("STATUS", "running"), set_by="system", replace_prefix=True
    )
    return it["fix"], extra


def test_sibling_fixers_of_one_red_run_do_not_hold_each_other(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reto 2026-11-19: the fixers of one red release build side by side.
    Each cluster brief repeats the run's whole digest, so every sibling
    names every other sibling's files on the same land target — the
    file-overlap hold used to run them one at a time. A fix node whose
    sibling (same digest) is building is not held at claim; without the
    sibling rule the shared digest holds it, as it holds any two builds
    on one release branch."""
    from precis.workers.executors._common import build_overlap_holds

    building, waiting = _sibling_fixers_one_building(store)
    with store.pool.connection() as conn:
        assert build_overlap_holds(conn, [waiting]) == set()
    plan = pd._load(store)
    assert pd._same_red_digest(plan, plan.nodes[waiting], plan.nodes[building])
    assert not pd._same_red_digest(plan, plan.nodes[waiting], plan.nodes[waiting])
    assert not pd._same_red_digest(plan, plan.nodes[waiting], None)

    monkeypatch.setattr(pd, "_same_red_digest", lambda plan, n, other: False)
    with store.pool.connection() as conn:
        assert build_overlap_holds(conn, [waiting]) == {waiting}


def test_fixers_of_different_red_runs_keep_the_file_overlap_hold(
    store: Store,
) -> None:
    """The sibling rule covers one digest only: a build that waits on no
    digest, or on another run's, is not a sibling."""
    from precis.workers.executors._common import build_overlap_holds

    building, waiting = _sibling_fixers_one_building(store)
    with store.pool.connection() as conn:
        conn.execute(
            "DELETE FROM links WHERE relation = 'blocked-by' AND src_ref_id = %s",
            (building,),
        )
    plan = pd._load(store)
    assert pd._digest_of(plan, plan.nodes[waiting]) is not None
    assert not pd._same_red_digest(plan, plan.nodes[waiting], plan.nodes[building])
    with store.pool.connection() as conn:
        assert build_overlap_holds(conn, [waiting]) == {waiting}
