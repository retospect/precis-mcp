"""``doctor_tick`` job_type — self-healing spine Layer 3
(``docs/backlog/doctor-tick-report.md``).

Registry/plumbing + ``run()`` are DB-backed (the report artifact is a real
``draft`` ref) with the LLM call stubbed via ``router.route``, mirroring
``test_plan_tick_claude.py``'s pattern for the claude-agent transport.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from precis.store import Store
from precis.utils.llm import router
from precis.utils.llm.router import LlmResult, Tier
from precis.workers import doctor_report
from precis.workers.job_types import doctor_tick as dt
from precis.workers.job_types import get_job_type, known_job_types
from precis.workers.review import _REVIEWER_DISALLOWED_TOOLS, reviewer_env_overlay

pytestmark = pytest.mark.db


# ── registry ─────────────────────────────────────────────────────


def test_registered_with_run() -> None:
    spec = get_job_type("doctor_tick")
    assert spec is not None
    assert spec.run is dt.run
    assert spec.dispatch is None  # hardcoded run(), not the plugin protocol
    assert spec.compatible_executors == frozenset({"claude_inproc"})
    assert "claude_bin" in spec.requires and "mcp_config" in spec.requires
    assert "doctor_tick" in known_job_types()


# ── run(): happy path writes the day's report ───────────────────


def _clean_result(text: str = "## Classification\nall green\n") -> LlmResult:
    return LlmResult(
        text=text,
        cost_usd=0.05,
        turns_used=4,
        model="claude-opus-5-5",
        tier=Tier.BIG,
        raw_text="<stream-json>",
        duration_s=12.3,
    )


def test_run_happy_path_writes_report_and_uses_deny_list(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def fake_dispatch(req: Any) -> LlmResult:
        seen["req"] = req
        return _clean_result()

    monkeypatch.setattr(router, "route", fake_dispatch)
    monkeypatch.setenv("PRECIS_MCP_CONFIG", "")

    outcome = dt.run(store=store, job_ref_id=1, params={})

    assert outcome.exit_code == 0
    assert outcome.error is None
    assert outcome.report_ref_id is not None

    req = seen["req"]
    assert req.tier is Tier.BIG
    assert req.tools_needed is True
    assert req.disallowed_tools == _REVIEWER_DISALLOWED_TOOLS
    assert "Today's UTC date is" in req.prompt

    date_tag = doctor_report.utc_date_tag()
    ref = doctor_report.find_report(store, date_tag)
    assert ref is not None
    assert int(ref.id) == outcome.report_ref_id
    body = doctor_report.latest_report(store)
    assert body is not None
    assert "Classification" in body.body
    assert "All-caps titles:" in body.body


def test_run_carries_the_reviewer_verb_deny_in_its_overlay(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The doctor shares the reviewer's tool-name deny, so it shares the
    server-side verb deny too: under the dispatch profile ``create`` carries
    edit/tag/link and the tool-name leg alone no longer holds."""
    seen: dict[str, Any] = {}

    def fake_dispatch(req: Any) -> LlmResult:
        seen["req"] = req
        return _clean_result()

    monkeypatch.setattr(router, "route", fake_dispatch)
    monkeypatch.setattr("precis.agentlog.open_run", lambda *a, **k: 31)
    monkeypatch.setenv("PRECIS_MCP_CONFIG", "")

    dt.run(store=store, job_ref_id=1, params={})

    overlay = seen["req"].env_overlay
    assert overlay["PRECIS_MCP_DENY_VERBS"] == "edit,delete,tag,link"
    assert overlay == reviewer_env_overlay(31)


def test_run_second_tick_same_day_appends_not_duplicates(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = iter(
        [
            _clean_result("## Classification\nfirst tick body"),
            _clean_result("## Classification\nsecond tick body"),
        ]
    )
    monkeypatch.setattr(router, "route", lambda req: next(calls))

    first = dt.run(store=store, job_ref_id=1, params={})
    second = dt.run(store=store, job_ref_id=2, params={})

    assert first.report_ref_id == second.report_ref_id
    report = doctor_report.latest_report(store)
    assert report is not None
    assert "first tick body" in report.body
    assert "second tick body" in report.body


def test_run_dispatch_error_is_a_failure_and_writes_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        router,
        "route",
        lambda req: LlmResult(
            text="",
            cost_usd=None,
            turns_used=None,
            model="m",
            tier=Tier.BIG,
            error="claude -p (agent) exited 1: boom",
        ),
    )

    outcome = dt.run(store=store, job_ref_id=1, params={})

    assert outcome.exit_code == 1
    assert outcome.report_ref_id is None
    assert "boom" in (outcome.error or "")
    date_tag = doctor_report.utc_date_tag()
    assert doctor_report.find_report(store, date_tag) is None


def test_run_empty_reply_is_a_failure(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(router, "route", lambda req: _clean_result(text="   "))

    outcome = dt.run(store=store, job_ref_id=1, params={})

    assert outcome.exit_code == 1
    assert outcome.report_ref_id is None
    assert "empty" in (outcome.error or "")


def test_run_missing_prompt_is_a_failure(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dt, "_load_prompt", lambda: None)

    outcome = dt.run(store=store, job_ref_id=1, params={})

    assert outcome.exit_code == 1
    assert outcome.report_ref_id is None
    assert outcome.error is not None


def test_run_strips_the_preamble_before_filing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        router,
        "route",
        lambda req: _clean_result(
            text="All writes are done. Filing the report now.\n\n"
            "## Classification\nall green\n"
        ),
    )

    outcome = dt.run(store=store, job_ref_id=1, params={})

    assert outcome.exit_code == 0
    report = doctor_report.latest_report(store)
    assert report is not None
    assert report.body.startswith("## Classification")
    assert "Filing the report now" not in report.body


def test_run_reply_without_a_classification_heading_is_a_failure(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not a report ⇒ nothing is filed and the job fails, so the tick shows up
    as a failure instead of putting shapeless prose in front of on-call."""
    monkeypatch.setattr(
        router, "route", lambda req: _clean_result(text="All done, nothing to report.")
    )

    outcome = dt.run(store=store, job_ref_id=1, params={})

    assert outcome.exit_code == 1
    assert outcome.report_ref_id is None
    assert "Classification" in (outcome.error or "")
    assert doctor_report.find_report(store, doctor_report.utc_date_tag()) is None


# ── gr482938: window-scoped pause parks, never fails ─────────────────────


def test_run_paused_dispatch_flags_the_outcome(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A taper refusal (``paused=True`` + ``retry_at``) surfaces on the
    outcome so the executor can park the job instead of failing it."""
    retry_at = datetime(2026, 10, 14, 6, 30, tzinfo=UTC)
    monkeypatch.setattr(
        router,
        "route",
        lambda req: LlmResult(
            text="",
            cost_usd=None,
            turns_used=None,
            model="m",
            tier=Tier.BIG,
            error="budget: claude quota low — big background work paused",
            paused=True,
            retry_at=retry_at,
        ),
    )

    outcome = dt.run(store=store, job_ref_id=1, params={})

    assert outcome.exit_code == 1
    assert outcome.paused is True
    assert outcome.retry_at == retry_at
    assert outcome.report_ref_id is None


def test_run_timed_out_pause_does_not_flag(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wall-clock timeout is ``paused`` too, but nothing rolls off —
    the outcome stays a plain failure (no park flag)."""
    monkeypatch.setattr(
        router,
        "route",
        lambda req: LlmResult(
            text="",
            cost_usd=None,
            turns_used=None,
            model="m",
            tier=Tier.BIG,
            error="timeout after 1200s",
            paused=True,
            timed_out=True,
        ),
    )

    outcome = dt.run(store=store, job_ref_id=1, params={})

    assert outcome.exit_code == 1
    assert outcome.paused is False


class _PausedSpec:
    """Stands in for the doctor_tick JobTypeSpec — a canned paused
    outcome instead of an LLM round-trip."""

    name = "doctor_tick"

    def run(self, **_kw: Any) -> dt.DoctorTickOutcome:
        return dt.DoctorTickOutcome(
            exit_code=1,
            text="",
            raw_text="",
            error="budget: claude quota low — big background work paused",
            duration_s=0.5,
            cost_usd=None,
            report_ref_id=None,
            paused=True,
            retry_at=None,
        )


def test_executor_parks_a_paused_tick(store: Store) -> None:
    """``_run_doctor_tick`` parks a paused outcome at waiting_time +
    wake_when (gr482938): the job re-runs when the window clears instead
    of landing failed and tripping the all-failing watchdog."""
    from precis.store.types import Tag
    from precis.workers.executors import claude_inproc as ci

    job = store.insert_ref(
        kind="job",
        slug=None,
        title="doctor_tick",
        meta={"executor": "claude_inproc", "job_type": "doctor_tick", "params": {}},
    )
    store.add_tag(
        job.id, Tag.closed("STATUS", "running"), set_by="system", replace_prefix=True
    )

    ci._run_doctor_tick(store, int(job.id), _PausedSpec())

    tags = {str(t) for t in store.tags_for(job.id)}
    assert "STATUS:waiting_time" in tags
    assert "STATUS:failed" not in tags
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta FROM refs WHERE ref_id = %s", (job.id,)
        ).fetchone()
        conn.commit()
    assert row is not None
    meta = row[0]
    assert meta["wake_when"]["kind"] == "at_time"
    assert meta["pause_parks"] == 1
