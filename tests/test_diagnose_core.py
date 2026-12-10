"""Gripe diagnosis on core: the scan and the job with gripes and runs on core.

The old gripe and job tables are frozen once the kinds move, so the scan must
read open gripes, comments and held keys from core and mint on ``job.run``,
and the job must check that it can write before it clones or calls the
model. Each Store door fails the test and the old content tables are renamed
away for the test's transaction (the pattern of ``test_gripe_validate_core``),
so a stray old read or write fails here instead of in production.

The job tests run on the executor's real dispatch context over a run the scan
minted, not on a fake context: a fake accepted a result call the executor
rejects (a minted run has no record of its own to put a result under).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put

from precis import jobapi, jobrun, liveness
from precis import settings as psettings
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.todocore import comments, read, status
from precis.utils import gripe_ops
from precis.utils.claude_agent import AgentResult
from precis.workers import diagnose_scan
from precis.workers.executors import claude_inproc
from precis.workers.executors._context import DispatchContext
from precis.workers.job_types import diagnose_gripe as dg

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection

#: The old content tables, renamed away for each test's transaction.
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")
HOLDER = jobrun.Holder("maple", "worker", "first")
LEASE = timedelta(minutes=5)

pytestmark = [pytest.mark.db, pytest.mark.usefixtures("job_run_enabled")]

REPLY = (
    "DIAGNOSIS:\n"
    "Root cause: the embedder client is not retried on a 503.\n"
    "Evidence: src/precis/workers/embed.py::EmbedHandler.process\n"
    "Proposed fix: wrap the call in the retry helper.\n"
    "Confidence: 0.92\n"
)
#: A credential-shaped string the secret scan masks.
SECRET = "sk-ant-api03-" + "Z" * 24


def _forbid_old(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "tx",
        "get_ref",
        "insert_ref",
        "stamp_ref_meta",
        "retire_ref",
        "add_tag",
        "remove_tag",
        "add_link",
        "tags_for",
        "has_tag",
        "list_refs",
    ):
        monkeypatch.setattr(
            store, name, Mock(side_effect=AssertionError(f"old store call {name}"))
        )
    monkeypatch.setattr(
        store,
        "chunks",
        SimpleNamespace(
            insert_chunks=Mock(side_effect=AssertionError("old chunks")),
            list_chunks_for_ref=Mock(side_effect=AssertionError("old chunks")),
        ),
    )


@pytest.fixture
def content(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Content]:
    types = registry_rows(content_db)
    for slug, code in (("gripe", "gr"), ("gripe_comment", "gcm")):
        if slug not in types:
            register_type(content_db, type=slug, code=code)
    if "related-to" not in registry_rows(content_db, links=True):
        link_type_put(content_db, slug="related-to")
    psettings.invalidate()
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,gripe")
    monkeypatch.setattr(read, "reader", lambda conn: Content(conn, actor=ACTOR))
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(content_db))
    _forbid_old(store, monkeypatch)
    content_db.execute("SET LOCAL lock_timeout = '5s'")
    for table in OLD_TABLES:
        content_db.execute(f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test")
    yield Content(content_db, actor=ACTOR)
    # The executor's context commits on the test's connection, which keeps the
    # renames: put the tables back whether or not they were rolled back.
    content_db.rollback()
    for table in OLD_TABLES:
        content_db.execute(
            f"ALTER TABLE IF EXISTS public.{table}_frozen_test RENAME TO {table}"
        )
    content_db.commit()


def _gripe(
    content: Content, state: str = "open", *comment: str, tags: tuple[str, ...] = ()
) -> int:
    row = content.put(
        "gripe", title=f"probe {state}", text="probe", tags=[f"STATUS:{state}", *tags]
    )
    for text in comment:
        content.put("gripe_comment", under=row.id, text=text)
    return row.id


def _runs(conn: psycopg.Connection[Any]) -> list[jobrun.Run]:
    return jobapi.runs(conn, jobapi.Where(job_type="diagnose_gripe"), order="oldest")


def _texts(content: Content, id: int) -> list[str]:
    return [str(r.text) for r in comments.pieces(content, id, "gripe_comment")]


def _results(content: Content, id: int) -> list[Any]:
    rows = content.find(types="job_result", under=id)
    assert isinstance(rows, list)
    return rows


# ── the scan ─────────────────────────────────────────────────────


def test_scan_mints_one_job_per_undiagnosed_gripe_once(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    writer: dict[str, int],
) -> None:
    fresh = _gripe(content)
    diagnosed = _gripe(content, "open", "DIAGNOSIS (auto, job 7):\nRoot cause: x")
    opted_out = _gripe(content, "open", tags=("no-groom",))
    closed = _gripe(content, "done")

    first = diagnose_scan.run_diagnose_scan_pass(store)
    assert (first.claimed, first.ok, first.failed) == (1, 1, 0)
    (run,) = _runs(content_db)
    assert run.idem_key == f"diagnose:{fresh}"
    assert run.params == {"gripe_id": fresh}

    # The next pass finds the key held and mints nothing.
    again = diagnose_scan.run_diagnose_scan_pass(store)
    assert (again.claimed, again.ok) == (0, 0)
    assert len(_runs(content_db)) == 1
    assert {diagnosed, opted_out, closed}.isdisjoint({fresh})


def test_scan_does_not_remint_a_gripe_whose_job_ended(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    writer: dict[str, int],
) -> None:
    """A failed job leaves no comment; its key still holds the gripe, so one
    failure costs one gripe a diagnosis, not the queue behind it."""
    gid = _gripe(content)
    diagnose_scan.run_diagnose_scan_pass(store)
    (run,) = _runs(content_db)
    assert jobrun.cancel(content_db, run.id) is not None
    again = diagnose_scan.run_diagnose_scan_pass(store)
    assert (again.claimed, again.ok) == (0, 0)
    assert [r.idem_key for r in _runs(content_db)] == [f"diagnose:{gid}"]


def test_a_second_scan_with_a_stale_selection_does_not_remint(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    """Review repro: two scans select the same gripe; the first mints and its
    run ends before the second mints. The live-key constraint alone would
    allow a second run; the any-state recheck under the key's lock refuses."""
    gid = _gripe(content)
    stale = diagnose_scan._core_select(store, 3)
    assert [g for g, _ in stale] == [gid]
    assert diagnose_scan._core_mint(store, gripe_id=gid, prio=None)
    (run,) = _runs(content_db)
    assert jobrun.cancel(content_db, run.id) is not None
    assert not diagnose_scan._core_mint(store, gripe_id=gid, prio=None)
    assert len(_runs(content_db)) == 1


def test_scan_pages_past_handled_gripes_to_an_eligible_one(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    writer: dict[str, int],
) -> None:
    """Review repro: the newest page is all handled, the eligible gripe is on
    a later page. The scan pages on instead of returning zero forever."""
    monkeypatch.setattr(diagnose_scan, "_PAGE", 2)
    eligible = _gripe(content)
    _gripe(content, "open", "DIAGNOSIS (auto, job 7):\nx")
    _gripe(content, "open", tags=("no-groom",))
    held = _gripe(content)
    assert diagnose_scan._core_mint(store, gripe_id=held, prio=None)
    first = diagnose_scan.run_diagnose_scan_pass(store)
    assert (first.claimed, first.ok) == (1, 1)
    assert {r.idem_key for r in _runs(content_db)} == {
        f"diagnose:{eligible}",
        f"diagnose:{held}",
    }


def test_scan_dry_run_reports_the_mints_and_makes_none(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dry run selects what a real pass would and mints nothing. Without
    the core writer it reports "would mint 0" and names the eligible gripes."""
    older = _gripe(content)
    newer = _gripe(content)
    _gripe(content, "open", "DIAGNOSIS (auto, job 7):\nx")
    monkeypatch.delattr(gripe_ops, dg._WRITER, raising=False)
    monkeypatch.setenv("PRECIS_DIAGNOSE_SCAN_DRY_RUN", "1")

    dry = diagnose_scan.run_diagnose_scan_pass(store)
    assert (dry.claimed, dry.ok, dry.failed, dry.report_only) == (0, 0, 0, True)
    assert dry.extra["would_mint"] == []
    assert dry.extra["blocked"] == "no core writer"
    assert sorted(dry.extra["eligible"]) == sorted([newer, older])
    assert (dry.extra["writer"], dry.extra["would_call"]) == (False, 0)
    assert _runs(content_db) == []

    monkeypatch.setattr(gripe_ops, dg._WRITER, lambda *a, **k: "written", raising=False)
    armed = diagnose_scan.run_diagnose_scan_pass(store)
    assert sorted(armed.extra["would_mint"]) == sorted([newer, older])
    assert (armed.extra["writer"], armed.extra["would_call"]) == (True, 2)
    assert _runs(content_db) == []

    # The real pass then mints exactly what the dry run named.
    real = diagnose_scan.run_diagnose_scan_pass(store, dry_run=False)
    assert real.ok == 2
    assert {r.idem_key for r in _runs(content_db)} == {
        f"diagnose:{newer}",
        f"diagnose:{older}",
    }


def test_scan_without_a_core_writer_mints_nothing_and_takes_no_key(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard: a lit pass with no ``comment_open_gripe`` would mint runs
    the job refuses, each holding its gripe's key forever. It mints none, so
    the gripes stay eligible for the pass that has the writer."""
    gids = [_gripe(content) for _ in range(4)]
    monkeypatch.delattr(gripe_ops, dg._WRITER, raising=False)

    for _ in range(3):
        idle = diagnose_scan.run_diagnose_scan_pass(store, dry_run=False)
        assert (idle.claimed, idle.ok, idle.failed, idle.report_only) == (
            0,
            0,
            0,
            True,
        )
        assert idle.extra["would_mint"] == []
        assert idle.extra["blocked"] == "no core writer"
        assert idle.extra["dry_run"] is False
    assert _runs(content_db) == []
    assert not any(diagnose_scan._core_held(content_db, g) for g in gids)

    monkeypatch.setattr(gripe_ops, dg._WRITER, lambda *a, **k: "written", raising=False)
    lit = diagnose_scan.run_diagnose_scan_pass(store, dry_run=False)
    assert lit.ok == 3


def test_scan_and_job_refuse_one_half_switch(
    store: Store,
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gripe(content)
    monkeypatch.delenv("PRECIS_JOB_RUN")
    with pytest.raises(dg.LayoutRefused, match="PRECIS_JOB_RUN=1"):
        diagnose_scan.run_diagnose_scan_pass(store)
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    with pytest.raises(dg.LayoutRefused, match="gripe in PRECIS_CORE_KINDS"):
        diagnose_scan.run_diagnose_scan_pass(store)


# ── the job ──────────────────────────────────────────────────────


class _Agent:
    """The model call's recorder; ``during`` runs inside the call."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.text = REPLY
        self.during: Callable[[], None] | None = None

    def __call__(self, **kwargs: Any) -> AgentResult:
        self.calls.append(kwargs)
        if self.during is not None:
            self.during()
        return AgentResult(
            final_text=self.text, cost_usd=0.5, turns_used=3, duration_s=2.0
        )


@pytest.fixture
def agent(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> _Agent:
    """A repo to clone, the sandbox ack, a recorder in place of the model, and
    the executor's worker identity with its transactions on the test's
    connection."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "f.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "i"],
        cwd=repo,
        check=True,
    )
    monkeypatch.setenv("PRECIS_FIX_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("PRECIS_FIX_REPO_DIR", str(repo))
    monkeypatch.delenv("PRECIS_FIX_REPOS", raising=False)
    monkeypatch.setenv("PRECIS_FIX_GRIPE_UNSANDBOXED_ACK", "1")
    monkeypatch.setenv("PRECIS_DIAGNOSE_CLAUDE_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("PRECIS_DIAGNOSE_AUTOPROMOTE", "1")
    monkeypatch.setattr(
        liveness, "worker_identity", lambda: (HOLDER.boot, HOLDER.process, HOLDER.host)
    )

    @contextmanager
    def tx() -> Iterator[psycopg.Connection[Any]]:
        yield content_db

    monkeypatch.setattr(store, "tx", tx)
    recorder = _Agent()
    monkeypatch.setattr(dg, "_spawn_claude", recorder)
    monkeypatch.setattr(dg, "_record_agent_cost", lambda *a, **k: None)
    return recorder


def _open_writer(
    store: Store,
    gid: int,
    text: str,
    *,
    tag: str | None = None,
    unless_startswith: str | None = None,
) -> str:
    """A stand-in for the core writer gripe_ops lacks (gr8887901), following
    the contract in ``diagnose_gripe._WRITER``: lock, then check open, then
    write. Test code only: the job adds no writer of its own."""
    with store.pool.connection() as conn:
        content = Content(conn, actor=ACTOR)
        content.lock([gid], wait=True)
        row = content.get(gid)[0]
        if row.retired_at is not None:
            return "gone"
        if status.status_or_open(row) != "open":
            return "not open"
        have = _texts(content, gid)
        if text in have:
            outcome = "already"
        elif unless_startswith and any(t.startswith(unless_startswith) for t in have):
            return "diagnosed"
        else:
            content.put("gripe_comment", under=gid, text=text)
            outcome = "written"
        if tag is not None and tag not in row.tags:
            content.tag(gid, add=[tag])
        return outcome


@pytest.fixture
def writer(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """The stand-in installed; ``fail`` counts writes to lose first."""
    state = {"fail": 0}

    def flaky(*args: Any, **kwargs: Any) -> str:
        if state["fail"]:
            state["fail"] -= 1
            raise RuntimeError("write lost")
        return _open_writer(*args, **kwargs)

    monkeypatch.setattr(gripe_ops, dg._WRITER, flaky, raising=False)
    return state


def _take(store: Store, conn: psycopg.Connection[Any], number: int) -> DispatchContext:
    run = jobrun.take(conn, number, HOLDER, LEASE)
    assert run is not None
    return claude_inproc._build_dispatch_context(
        store, number, "diagnose", jobapi.run_meta(run)
    )


def _start(store: Store, conn: psycopg.Connection[Any], gid: int) -> DispatchContext:
    """Mint the gripe's run the way the scan does and take it."""
    assert diagnose_scan._core_mint(store, gripe_id=gid, prio=None)
    return _take(store, conn, _runs(conn)[-1].id)


def _state(conn: psycopg.Connection[Any], number: int) -> str:
    run = jobrun.get(conn, number)
    assert run is not None
    return run.state


def _events(conn: psycopg.Connection[Any], number: int) -> str:
    return "\n".join(
        str((e.payload or {}).get("text", ""))
        for e in jobapi.history(conn, [number])
        if e.event.startswith("job.")
    )


def test_job_refuses_without_a_core_writer_before_any_spend(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    agent: _Agent,
) -> None:
    ctx = _start(store, content_db, _gripe(content))
    dg._dispatch(ctx, None)
    assert _state(content_db, ctx.ref_id) == "cancelled"
    assert "gr8887901" in _events(content_db, ctx.ref_id)
    assert agent.calls == []


def test_job_refuses_a_gripe_it_cannot_write_before_any_spend(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    agent: _Agent,
    writer: dict[str, int],
) -> None:
    cases = (
        (_gripe(content, "done"), "not open"),
        (999_999_999, "not found"),
        (_gripe(content, "open", "DIAGNOSIS (auto, job 7):\nx"), "already carries"),
    )
    for gid, reason in cases:
        ctx = _start(store, content_db, gid)
        dg._dispatch(ctx, None)
        assert _state(content_db, ctx.ref_id) == "cancelled"
        events = _events(content_db, ctx.ref_id)
        assert "diagnose_gripe refused" in events and reason in events
    assert agent.calls == []


def test_job_refuses_off_core_before_any_spend(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    agent: _Agent,
    writer: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _start(store, content_db, _gripe(content))
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    dg._dispatch(ctx, None)
    assert _state(content_db, ctx.ref_id) == "cancelled"
    assert "gripe in PRECIS_CORE_KINDS" in _events(content_db, ctx.ref_id)
    assert agent.calls == []


def test_a_scan_minted_run_succeeds_with_one_result_under_the_gripe(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    agent: _Agent,
    writer: dict[str, int],
) -> None:
    """Review repro: the minted run has no record of its own, so a result
    without an explicit parent failed the run after the comment committed."""
    gid = _gripe(content)
    ctx = _start(store, content_db, gid)
    minted = jobrun.get(content_db, ctx.ref_id)
    assert minted is not None and minted.record is None
    dg._dispatch(ctx, None)
    assert len(agent.calls) == 1
    assert _state(content_db, ctx.ref_id) == "succeeded"
    (text,) = _texts(content, gid)
    assert text.startswith(f"DIAGNOSIS (auto, job {ctx.ref_id}):\nDIAGNOSIS:")
    row = content.get(gid)[0]
    assert dg.AUTOFIX_TAG in row.tags and status.status(row) == "open"
    (result,) = _results(content, gid)
    assert result.data["kind"] == "gripe.diagnosis"
    assert result.data["run"] == ctx.ref_id
    assert text.endswith(str(result.text))
    # The scan reads the comment as the diagnosis.
    assert diagnose_scan.run_diagnose_scan_pass(store).claimed == 0


def test_a_credential_in_the_reply_is_masked_everywhere_and_replays_agree(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    agent: _Agent,
    writer: dict[str, int],
) -> None:
    """Review repro: the saved copy was masked but the comment was not, and a
    reclaim then wrote a second, redacted comment."""
    agent.text = REPLY + f"Evidence: the key {SECRET} appears in the log.\n"
    gid = _gripe(content)
    ctx = _start(store, content_db, gid)
    writer["fail"] = 1
    dg._dispatch(ctx, None)
    assert _state(content_db, ctx.ref_id) == "waiting_time"
    assert _texts(content, gid) == []
    # The run is woken and reclaimed: a new context for the same run.
    assert jobrun.wake(content_db, ctx.ref_id)
    dg._dispatch(_take(store, content_db, ctx.ref_id), None)
    (text,) = _texts(content, gid)
    (result,) = _results(content, gid)
    assert SECRET not in text and SECRET not in str(result.text)
    assert "<redacted" in text  # masked in place, not dropped
    assert text.endswith(str(result.text))
    assert len(agent.calls) == 1


def test_a_reclaim_after_a_failed_comment_write_pays_once(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    agent: _Agent,
    writer: dict[str, int],
) -> None:
    gid = _gripe(content)
    ctx = _start(store, content_db, gid)
    writer["fail"] = 1
    dg._dispatch(ctx, None)
    assert len(agent.calls) == 1
    assert _state(content_db, ctx.ref_id) == "waiting_time"
    assert _texts(content, gid) == []
    assert len(_results(content, gid)) == 1

    assert jobrun.wake(content_db, ctx.ref_id)
    dg._dispatch(_take(store, content_db, ctx.ref_id), None)
    assert len(agent.calls) == 1
    assert _state(content_db, ctx.ref_id) == "succeeded"
    assert len(_texts(content, gid)) == 1
    assert len(_results(content, gid)) == 1


def test_an_explicit_retry_after_the_run_failed_pays_once(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    agent: _Agent,
    writer: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review repro: comment writes exhaust the defer limit, the run fails, and
    a retry attempt has fresh scratch data. The result is under the gripe, so
    the retry finds it before any model check and spends nothing."""
    gid = _gripe(content)
    ctx = _start(store, content_db, gid)
    writer["fail"] = 1
    monkeypatch.setattr(claude_inproc, "_park_job_until", lambda *a, **k: False)
    dg._dispatch(ctx, None)
    assert _state(content_db, ctx.ref_id) == "failed"
    assert _texts(content, gid) == []

    retry = jobrun.retry(content_db, ctx.ref_id, jobapi.WORKER_ACTOR)
    assert retry != ctx.ref_id
    # A model that is not configured must not matter: the result is read first.
    monkeypatch.setenv("PRECIS_DIAGNOSE_CLAUDE_MODEL", "not-a-claude-model")
    dg._dispatch(_take(store, content_db, retry), None)
    assert len(agent.calls) == 1
    assert _state(content_db, retry) == "succeeded"
    (text,) = _texts(content, gid)
    # The comment names the run that paid, not the retry.
    assert text.startswith(f"DIAGNOSIS (auto, job {ctx.ref_id}):")


def test_a_gripe_closed_during_the_call_gets_no_comment_and_no_tag(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    agent: _Agent,
    writer: dict[str, int],
) -> None:
    """Review repro: the open check is made under the lock at write time, so a
    gripe closed while the model ran gets neither the comment nor auto-fix."""
    gid = _gripe(content)
    agent.during = lambda: content.tag(gid, add=["STATUS:done"])
    ctx = _start(store, content_db, gid)
    dg._dispatch(ctx, None)
    assert len(agent.calls) == 1
    assert _state(content_db, ctx.ref_id) == "succeeded"
    assert _texts(content, gid) == []
    row = content.get(gid)[0]
    assert dg.AUTOFIX_TAG not in row.tags and status.status(row) == "done"
    assert len(_results(content, gid)) == 1
    assert "not open" in _events(content_db, ctx.ref_id)
