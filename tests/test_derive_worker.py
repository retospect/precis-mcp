"""Core work integration on the shared Content fixture, with local fake clients."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Event
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from mcp_dispatch_pg import Content, Pool
from mcp_dispatch_pg.pool import Holder
from psycopg.pq import TransactionStatus

from precis.content import EmbedderAdapter
from precis.derive import summary_generate
from precis.derive.compute import Context, Source, keyword, summary, vector
from precis.derive.loop import _retry_at, drain_once
from precis.derive.policy import DerivePolicy, for_type
from precis.derive.summary_prompt import GIST_REPAIR_ATTEMPTS, GistRejectedError
from precis.embedder import EmbedderUnavailable, MockEmbedder
from precis.testing.content import (
    ACTOR,
    FAKE_EMBEDDER,
    derive_result_rows,
    derive_work_rows,
    reapply_module,
)
from precis.utils.llm.router import DispatchError

TEXT = (
    "Porous catalysts retain carbon dioxide at 25 °C while permitting selective "
    "transport through narrow channels. Measurements show stable adsorption over "
    "repeated cycles. The framework remains intact after heating, and molecular "
    "simulations attribute the selectivity to interactions with polar sites."
)


class FakeModel:
    """Return a contract-valid reply and retain the exact prompts."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[list[dict[str, str]]] = []

    def complete(self, messages: list[dict[str, str]]) -> Any:
        self.calls.append(messages)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            text="BRIEF: porous catalysts selectively adsorb carbon dioxide\n"
            "DETAIL: stable adsorption across repeated cycles; polar sites govern selectivity.",
            total_tokens=24,
        )


class FakeEmbedder(MockEmbedder):
    """Inspect computation and optionally edit the record while embedding it."""

    def __init__(self, before: Callable[[], None] | None = None) -> None:
        super().__init__(dim=8, model=FAKE_EMBEDDER)
        self.before = before
        self.calls: list[list[str]] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(texts)
        if self.before is not None:
            callback, self.before = self.before, None
            callback()
        return super().embed(texts)


class BorrowedPool(Pool):
    """Commit each phase on the existing disposable fixture's connection."""

    def __init__(self, connection: psycopg.Connection[Any]) -> None:
        self.connection = connection

    @property
    def holder(self) -> Holder:
        return Holder("test-host", "derive-test", "test-boot")

    @contextmanager
    def own(self) -> Iterator[psycopg.Connection[Any]]:
        try:
            yield self.connection
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise


@pytest.mark.db
def test_memory_round_stores_all_groups(
    content_db: psycopg.Connection[Any],
    content: Content,
) -> None:
    row = Content(content_db, actor=ACTOR).put(
        "memory", title="Adsorption", text=TEXT * 9
    )
    assert {w[0] for w in derive_work_rows(content_db, row.id)} == {
        "vector",
        "summary",
    }
    backend = FakeEmbedder(lambda: _assert_no_transaction(content_db))
    model = FakeModel()
    counts = drain_once(BorrowedPool(content_db), embed=backend, model=model)
    saved = derive_result_rows(content_db, row.id)
    assert saved["vectors"][0][:2] == (FAKE_EMBEDDER, "body")
    assert saved["vectors"][0][3] == row.hash
    assert saved["keywords"] == []
    assert {v[1] for v in saved["vectors"]} == {"body", "summary"}
    assert saved["summaries"][0] == (
        "short",
        "porous catalysts selectively adsorb carbon dioxide\n\n"
        "stable adsorption across repeated cycles; polar sites govern selectivity.",
        row.hash,
    )
    assert derive_work_rows(content_db, row.id) == []
    assert counts["summary"]["ok"] == 1
    assert len(model.calls) == 1


def _assert_no_transaction(connection: psycopg.Connection[Any]) -> None:
    assert connection.info.transaction_status == TransactionStatus.IDLE


@pytest.mark.db
def test_edit_invalidates_claim_and_preserves_new_work(
    content_db: psycopg.Connection[Any],
    content: Content,
) -> None:
    writer = Content(content_db, actor=ACTOR)
    row = writer.put("memory", title="Before", text=TEXT)
    # Keep namespace tag vectors out of this callback's claim batch.
    drain_once(BorrowedPool(content_db), artifacts=("vector",), embed=FakeEmbedder())
    writer.edit(row.id, text=TEXT + " The wording changed.")

    def edit() -> None:
        _assert_no_transaction(content_db)
        writer.edit(row.id, text=TEXT + " Another revision.")
        content_db.commit()

    counts = drain_once(
        BorrowedPool(content_db),
        artifacts=("vector",),
        embed=FakeEmbedder(edit),
    )
    assert counts["vector"]["stale"] == 1
    assert derive_result_rows(content_db, row.id)["vectors"] == []
    assert {w[:2] for w in derive_work_rows(content_db, row.id)} == {
        ("vector", "pending"),
        ("summary", "pending"),
    }


@pytest.mark.db
def test_short_keyword_completes_without_result(
    content_db: psycopg.Connection[Any],
    content: Content,
) -> None:
    row = Content(content_db, actor=ACTOR).put(
        "memory", title="Short", text="Too short."
    )
    backend = FakeEmbedder()
    counts = drain_once(BorrowedPool(content_db), artifacts=("keyword",), embed=backend)
    assert counts["keyword"]["claimed"] == 0
    assert derive_result_rows(content_db, row.id)["keywords"] == []
    assert "keyword" not in {w[0] for w in derive_work_rows(content_db, row.id)}
    assert backend.calls == []


@pytest.mark.db
def test_embedder_outage_retries_and_model_error_parks(
    content_db: psycopg.Connection[Any],
    content: Content,
) -> None:
    row = Content(content_db, actor=ACTOR).put("memory", title="Outage", text=TEXT * 9)

    class Unavailable(FakeEmbedder):
        def embed(self, texts: list[str]) -> list[list[float]]:
            raise EmbedderUnavailable("warming")

    before = datetime.now(UTC)
    counts = drain_once(
        BorrowedPool(content_db),
        artifacts=("vector", "summary"),
        embed=Unavailable(),
        model=FakeModel(RuntimeError("model broke")),
    )
    work = {w[0]: w[1:] for w in derive_work_rows(content_db, row.id)}
    state, due, error = work["vector"]
    assert (
        state == "pending" and due is not None and due >= before + timedelta(seconds=60)
    )
    assert error == "warming"
    assert work["summary"] == ("failed", None, "model broke")
    assert counts["summary"]["parked"] == 1


@pytest.mark.db
def test_tag_migration_only_enqueues_vector(
    content_db: psycopg.Connection[Any],
    content: Content,
) -> None:
    reapply_module(content_db)
    row = Content(content_db, actor=ACTOR).put(
        "tag", title="topic", names=[("tag", "topic:")]
    )
    assert [w[0] for w in derive_work_rows(content_db, row.id)] == ["vector"]


@pytest.mark.db
def test_deferred_vector_equals_content_write_vector(
    content_db: psycopg.Connection[Any],
    content: Content,
) -> None:
    backend = FakeEmbedder()
    deferred = Content(content_db, actor=ACTOR).put(
        "memory", title="Same title", text=TEXT
    )
    immediate = Content(content_db, actor=ACTOR, embed=EmbedderAdapter(backend)).put(
        "memory",
        title="Same title",
        text=TEXT,
    )
    drain_once(BorrowedPool(content_db), artifacts=("vector",), embed=backend)
    lhs = derive_result_rows(content_db, deferred.id)["vectors"][0][2]
    rhs = derive_result_rows(content_db, immediate.id)["vectors"][0][2]
    assert lhs == rhs


@pytest.mark.db
def test_numeric_dump_stores_tag_without_calling_model(
    content_db: psycopg.Connection[Any],
    content: Content,
) -> None:
    row = Content(content_db, actor=ACTOR).put("memory", text="1234567890 " * 250)
    model = FakeModel()
    drain_once(BorrowedPool(content_db), artifacts=("summary",), model=model)
    assert derive_result_rows(content_db, row.id)["summaries"][0][1] == "(tabular data)"
    assert model.calls == []


def test_compute_adapters_and_generic_memory_policy() -> None:
    source = Source("Title", TEXT, "memory", b"revision")
    backend = FakeEmbedder()
    policy = DerivePolicy()
    body = vector(source, policy, backend)
    assert body is not None
    assert backend.calls == [["Title\n\n" + TEXT]]
    result = keyword(source, body, policy, backend)
    assert result is not None and result.terms and "25 °C" in result.terms
    model = FakeModel()
    assert summary(source, Context(), policy, model)
    assert "a document;" in model.calls[0][0]["content"]
    assert not for_type("memory").keyword and for_type("memory").summary_bytes


@pytest.mark.parametrize("slug", ["references", "scan_geometry", "paper_note", "field"])
def test_skipped_type_policy(slug: str) -> None:
    policy = for_type(slug)
    assert not any(policy.eligible(a, TEXT) for a in ("vector", "keyword", "summary"))


@pytest.mark.parametrize("slug", ["table", "figure", "equation", "card_custom", "tag"])
def test_vector_only_policy(slug: str) -> None:
    policy = for_type(slug)
    assert policy.eligible("vector", TEXT)
    assert not policy.eligible("keyword", TEXT)
    assert not policy.eligible("summary", TEXT)


def test_numeric_bypass_and_inclusive_limits() -> None:
    model = FakeModel()
    policy = DerivePolicy()
    source = Source("", "9" * 200, "memory", b"revision")
    assert summary(source, Context(), policy, model) == "(tabular data)"
    assert model.calls == []
    assert not policy.eligible("keyword", "x" * 149)
    assert policy.eligible("keyword", "x" * 150)
    assert not policy.eligible("summary", "x" * 199)
    assert policy.eligible("summary", "x" * 16000)
    assert not policy.eligible("summary", "x" * 16001)


def test_breaker_horizon_and_generic_parking() -> None:
    hint = datetime.now(UTC) + timedelta(minutes=3)
    assert (
        _retry_at(DispatchError("spending paused", paused=True, retry_at=hint)) == hint
    )
    before = datetime.now(UTC)
    retry = _retry_at(DispatchError("budget", reason_class="budget"))
    assert retry is not None and retry >= before + timedelta(minutes=15)
    assert _retry_at(RuntimeError("bad output")) is None


def test_stopped_round_claims_nothing() -> None:
    stop = Event()
    stop.set()
    pool = SimpleNamespace(own=lambda: pytest.fail("must not claim after stop"))
    counts = drain_once(cast(Pool, pool), stop=stop)
    assert all(outcomes["claimed"] == 0 for outcomes in counts.values())


def test_numeric_projection_matches_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    from precis.derive import compute

    spellings = ["12", "1.5e-2", "12 nm", "+.25", "NaN", "1e1234", "12"]
    monkeypatch.setattr(compute, "extract_numerics_wide", lambda text: spellings)
    backend = FakeEmbedder()
    result = keyword(
        Source("", TEXT, "memory", b"rev"), [1.0] * 8, DerivePolicy(), backend
    )
    assert result is not None
    assert result.numbers == [
        Decimal("12"),
        Decimal("1.5e-2"),
        Decimal(".25"),
        Decimal("12"),
    ]
    assert set(spellings) <= set(result.terms)
    assert result.terms == sorted(set(result.terms))


def test_summary_preserves_prompt_context_and_policy_noun() -> None:
    model = FakeModel()
    context = Context(
        doc_card="Title: Complete card\nAuthors: Example author\nAbstract: Adsorption.",
        keywords=["adsorption"],
        numerics=["25 °C"],
        section_path=["Results", "Selectivity"],
    )
    summary(
        Source("Fallback", TEXT, "memory", b"rev"),
        context,
        DerivePolicy(summary_noun="passage"),
        model,
    )
    system, user = model.calls[0]
    assert "a passage;" in system["content"]
    assert context.doc_card in system["content"]
    assert "Results › Selectivity" in user["content"]
    assert "Keywords: adsorption" in user["content"]
    assert "Quantities: 25 °C" in user["content"]
    assert user["content"].endswith(TEXT)


def test_lease_renews_during_slow_computation(monkeypatch: pytest.MonkeyPatch) -> None:
    from precis.derive import loop

    renewed = Event()
    calls = []

    def renew(*args: Any) -> bool:
        calls.append(args)
        renewed.set()
        return True

    monkeypatch.setattr(loop, "work_renew", renew)
    holder = Holder("test-host", "derive-test", "test-boot")
    pool = SimpleNamespace(own=lambda: nullcontext(None), holder=holder)
    claim = SimpleNamespace(record=5, artifact="summary")
    from mcp_dispatch_pg.work import Work

    lease = timedelta(milliseconds=30)
    with loop._heartbeat(cast(Pool, pool), [cast(Work, claim)], lease):
        assert renewed.wait(timeout=1), "slow work must retain its lease"
    assert calls[0][1:] == (5, "summary", holder, lease)


def test_cli_refuses_uncopied_database(monkeypatch: pytest.MonkeyPatch) -> None:
    from precis.cli import _build_parser
    from precis.cli import derive as command

    closed = []
    store = SimpleNamespace(close=lambda: closed.append(True))
    monkeypatch.setattr(
        command, "Store", SimpleNamespace(connect=lambda address: store)
    )
    monkeypatch.setattr(command, "resolve_dsn", lambda address: "dbname=test")
    monkeypatch.setattr(command, "is_copied", lambda store: False)
    monkeypatch.setattr(
        command,
        "Pool",
        lambda *a, **k: pytest.fail("must refuse before opening worker pool"),
    )
    args = _build_parser(("derive", "run")).parse_args(["derive", "run", "--once"])
    with pytest.raises(SystemExit, match="has not been copied"):
        command.run(args)
    assert closed == [True]


def test_cli_repeated_artifact_and_positive_batch() -> None:
    from precis.cli import _build_parser

    parser = _build_parser(("derive", "run"))
    args = parser.parse_args(
        [
            "derive",
            "run",
            "--once",
            "--artifact",
            "keyword",
            "--artifact",
            "summary",
            "--batch",
            "2",
        ]
    )
    assert args.once and args.artifact == ["keyword", "summary"] and args.batch == 2
    with pytest.raises(SystemExit):
        parser.parse_args(["derive", "run", "--batch", "0"])


def test_cli_reports_only_rounds_with_work(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from contextlib import nullcontext

    from precis.cli import _build_parser
    from precis.cli import derive as command

    store = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(
        command, "Store", SimpleNamespace(connect=lambda address: store)
    )
    monkeypatch.setattr(command, "resolve_dsn", lambda address: "dbname=test")
    monkeypatch.setattr(command, "is_copied", lambda store: True)
    monkeypatch.setattr(command, "bind_process_store", lambda store: None)
    monkeypatch.setattr(command, "Pool", lambda *a, **k: nullcontext(object()))

    def idle(claimed: int) -> dict[str, dict[str, int]]:
        return {"vector": {"claimed": claimed, "ok": claimed}}

    monkeypatch.setattr(
        command, "drain", lambda pool, **kwargs: iter([idle(0), idle(2), idle(0)])
    )
    args = _build_parser(("derive", "run")).parse_args(
        ["derive", "run", "--artifact", "vector"]
    )
    command.run(args)
    assert capsys.readouterr().out.splitlines() == [
        "derive: draining vector",
        "derive: vector claimed=2 ok=2",
    ]


def test_worker_derive_refuses_legacy_before_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import ExitStack

    from precis.cli._worker_passes import build_ref_passes

    monkeypatch.setattr("precis.content.is_copied", lambda store: False)
    with ExitStack() as stack, pytest.raises(SystemExit, match="precis port"):
        build_ref_passes(
            cast(Any, object()),
            {"derive"},
            once=True,
            stack=stack,
            dsn="unused",
            stop=Event(),
        )


@pytest.mark.db
def test_selected_worker_drains_content_and_closes_pool(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import ExitStack

    from precis.cli._worker_passes import build_ref_passes
    from precis.derive import loop
    from precis.workers import services
    from precis.workers.runner import _service_name

    backend = FakeEmbedder(lambda: _assert_no_transaction(content_db))
    model = FakeModel()
    opened: list[str] = []
    closed: list[bool] = []

    @contextmanager
    def pool(address: str, *, process: str) -> Iterator[Pool]:
        opened.append(process)
        try:
            yield BorrowedPool(content_db)
        finally:
            closed.append(True)

    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "derive")
    monkeypatch.setattr("precis.content.is_copied", lambda store: True)
    monkeypatch.setattr("mcp_dispatch_pg.Pool", pool)
    monkeypatch.setattr(loop, "configured_embedder", lambda: backend)
    monkeypatch.setattr(loop, "DispatchClient", lambda **kwargs: model)
    selected = services.selected()
    assert selected is not None
    assert selected.passes == {"derive", "heartbeat"}
    assert selected.jobs == frozenset()
    stop = Event()
    with ExitStack() as stack:
        passes = build_ref_passes(
            cast(Any, object()),
            selected.passes,
            once=False,
            dsn="postgresql://unused/db",
            stack=stack,
            stop=stop,
        )
        (derive,) = [p for p in passes if _service_name(p) == "derive"]
        # Clear the fixture's namespace tag vectors before measuring one Memory.
        assert derive(64).failed == 0
        assert derive(1).claimed == 0
        record = Content(content_db, actor=ACTOR).put(
            "memory", title="Adsorption", text=TEXT * 9
        )
        first = derive(1)
        assert (first.handler, first.claimed, first.ok, first.failed) == (
            "derive",
            3,
            3,
            0,
        )
        assert derive_work_rows(content_db, record.id) == []
        saved = derive_result_rows(content_db, record.id)
        assert saved["vectors"][0][3] == record.hash
        assert saved["keywords"] == []
        assert saved["summaries"][0][2] == record.hash
        assert derive(1).claimed == 0
        stop.set()
        later = Content(content_db, actor=ACTOR).put(
            "memory", title="Leave queued", text=TEXT
        )
        assert derive(1).claimed == 0
        assert len(derive_work_rows(content_db, later.id)) == 2
        assert len(opened) == 1 and not closed
    assert closed == [True]


SOURCE = Source("Title", TEXT, "memory", b"rev")
LEAK = "Let me analyze this passage. It is about porous catalysts."
OVERRUN = "BRIEF: " + " ".join(f"word{i}" for i in range(40)) + "\nDETAIL: d."
INVENTED_ID = (
    "BRIEF: porous catalysts adsorb carbon dioxide\nDETAIL: see arXiv:2301.12345."
)


class ScriptedModel(FakeModel):
    """Serve scripted (text, model) replies, then FakeModel's valid reply."""

    def __init__(self, replies: list[tuple[str, str]]) -> None:
        super().__init__()
        self.replies = list(replies)

    def complete(self, messages: list[dict[str, str]]) -> Any:
        if not self.replies:
            return super().complete(messages)
        self.calls.append(messages)
        text, model = self.replies.pop(0)
        return SimpleNamespace(text=text, total_tokens=None, model=model)


@pytest.mark.parametrize(
    ("reply", "reason"),
    [(LEAK, "reasoning preamble"), (OVERRUN, "brief grossly over budget (40 words)")],
)
def test_summary_rejection_is_terminal_after_repairs(
    monkeypatch: pytest.MonkeyPatch, reply: str, reason: str
) -> None:
    monkeypatch.setattr(summary_generate, "drain_requested", lambda: False)
    model = ScriptedModel([(reply, "m")] * (1 + GIST_REPAIR_ATTEMPTS))
    with pytest.raises(GistRejectedError) as caught:
        summary(SOURCE, Context(), DerivePolicy(), model)
    assert str(caught.value) == reason
    assert len(model.calls) == 1 + GIST_REPAIR_ATTEMPTS  # no escalation in derive


def test_summary_names_each_turns_rejection_and_model(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(summary_generate, "drain_requested", lambda: False)
    model = ScriptedModel(
        [(LEAK, "small-a"), (OVERRUN, "small-b"), (INVENTED_ID, "small-c")]
    )
    with caplog.at_level(logging.WARNING), pytest.raises(GistRejectedError) as caught:
        summary(SOURCE, Context(), DerivePolicy(), model)
    assert "2301.12345" in str(caught.value)
    repairs = [call[-1]["content"] for call in model.calls[1:]]
    assert "reasoning preamble" in repairs[0]
    assert "brief grossly over budget" in repairs[1]
    lines = [r.getMessage() for r in caplog.records]
    rejected = [m for m in lines if "candidate rejected" in m]
    assert "model=small-a" in rejected[0] and "model=small-b" in rejected[1]
    assert "model=small-c" in rejected[2] and "2301.12345" in rejected[2]


@pytest.mark.db
@pytest.mark.parametrize("signal", ["worker", "command"])
def test_interrupted_summary_stays_pending_and_stops_the_batch(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
    signal: str,
) -> None:
    writer = Content(content_db, actor=ACTOR)
    rows = [writer.put("memory", title=t, text=TEXT * 9) for t in ("One", "Two")]
    stop = Event()
    monkeypatch.setattr(summary_generate, "drain_requested", lambda: signal == "worker")

    class StoppingModel(ScriptedModel):
        def complete(self, messages: list[dict[str, str]]) -> Any:
            if signal == "command":
                stop.set()
            return super().complete(messages)

    model = StoppingModel([(LEAK, "small-a")])
    counts = drain_once(
        BorrowedPool(content_db), artifacts=("summary",), model=model, stop=stop
    )
    assert stop.is_set()
    assert counts["summary"]["claimed"] == 2
    assert (counts["summary"]["retry"], counts["summary"]["parked"]) == (1, 0)
    assert len(model.calls) == 1  # the second claim was never dispatched
    work = [
        {w[0]: w[1:] for w in derive_work_rows(content_db, r.id)}["summary"]
        for r in rows
    ]
    assert all(state != "failed" for state, _due, _error in work)
    assert sum("interrupted" in (error or "") for *_, error in work) == 1
    assert all(derive_result_rows(content_db, r.id)["summaries"] == [] for r in rows)
    monkeypatch.setattr(summary_generate, "drain_requested", lambda: False)
    retry = drain_once(
        BorrowedPool(content_db), artifacts=("summary",), model=FakeModel()
    )
    assert retry["summary"]["ok"] == 1


@pytest.mark.db
def test_summary_dispatch_keeps_token_headroom(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.derive import loop
    from precis.derive.summary_generate import SUMMARIZE_DISPATCH_MAX_TOKENS
    from precis.utils.llm.local_client import LlmConfig

    Content(content_db, actor=ACTOR).put("memory", title="Headroom", text=TEXT * 9)
    seen: dict[str, Any] = {}
    model = FakeModel()

    def client(**kwargs: Any) -> FakeModel:
        seen.update(kwargs)
        return model

    monkeypatch.setattr(loop, "DispatchClient", client)
    counts = drain_once(BorrowedPool(content_db), artifacts=("summary",))
    assert counts["summary"]["ok"] == 1
    assert seen["max_tokens"] == SUMMARIZE_DISPATCH_MAX_TOKENS > LlmConfig.max_tokens
    assert seen["source"] == "llm_summarize"
