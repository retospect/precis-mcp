"""Regression coverage for the weekly full-ledger cadence."""

from datetime import UTC, datetime

from precis.store.store import Store
from precis.tool_ledger import ToolCallRecord, arg_sample, record_call
from precis.workers import call_errors, call_patterns, scheduler

BAD_INPUT = "[error:BadInput] unknown argument 'old'"


def test_window_counts_each_failure_once_per_detector() -> None:
    now = datetime.now(UTC)

    def call(
        verb: str,
        kind: str,
        *,
        session: str | None = "a",
        error: str | None = None,
        sample: dict[str, str] | None = None,
    ) -> call_patterns.Call:
        return call_patterns.Call(
            session,
            now,
            verb,
            kind,
            "error" if error else "ok",
            "BadInput" if error == BAD_INPUT else "Internal" if error else None,
            error,
            list(sample or {}),
            sample,
        )

    error = call("put", "memory", error=BAD_INPUT, sample={"old": "value"})
    other = call("get", "todo")
    help_call = call("search", "skill", sample={"q": "precis-memory-help"})
    success = call("put", "memory", sample={"new": "value"})
    calls = [
        error,
        other,
        other,
        help_call,
        help_call,
        success,
        error,
        other,
        other,
        other,
        help_call,
        other,
        success,
        call("put", "memory", session="b", error=BAD_INPUT),
        call("put", "memory", session="b", error=BAD_INPUT),
        call("put", "memory", session="b", error=BAD_INPUT),
        call("get", "job", session="c", error="fault"),
        call("get", "job", session=None, error="unattributed"),
        call("get", "todo", session="d", error=BAD_INPUT),
        call("search", "skill", session="d", sample={"q": "precis-todo-help"}),
        call("get", "todo", session="e", error=BAD_INPUT),
        call("search", "skill", session="e", sample={"q": "precis-todo-help"}),
        call("put", "memory", session="f", error=BAD_INPUT, sample={"old": "value"}),
        call("put", "memory", session="f", sample={"new": "value"}),
    ]
    count, findings, rejects, below = call_patterns._detect(calls, now)
    assert count == len(calls)
    by_detector = {finding.detector: finding for finding in findings}
    assert set(by_detector) == {"misuse", "post-error help-seeking", "retry-to-success"}
    misuse = by_detector["misuse"]
    assert misuse.kind == "memory"
    assert misuse.n == 6
    assert misuse.sessions == {"a", "b", "f"}
    help_seeking = by_detector["post-error help-seeking"]
    assert help_seeking.kind == "todo"
    assert help_seeking.n == 2
    assert help_seeking.sessions == {"d", "e"}
    assert "precis-todo-help" in next(iter(help_seeking.evidence))
    retry = by_detector["retry-to-success"]
    assert retry.kind == "memory"
    assert retry.n == 2
    assert retry.sessions == {"a", "f"}
    assert "added new, removed old" in next(iter(retry.evidence))
    # Lone occurrences never become findings; they are counted for the
    # digest instead: one help-seeking (session a) and two abandons
    # (sessions b and c).
    assert dict(below) == {"post-error help-seeking": 1, "abandon": 2}
    assert len(rejects) == 2


def test_weekly_pass_reproduces_rejections_and_bumps_existing_gripes(
    store: Store,
) -> None:
    for session in ("first", "second"):
        for seq in range(1, 4):
            record_call(
                store,
                ToolCallRecord(
                    verb="put",
                    kind="memory",
                    input_keys=["kind", "args"],
                    outcome="error",
                    error_type="BadInput",
                    error_head=BAD_INPUT,
                    session_id=session,
                    seq=seq,
                    arg_sample=arg_sample({"args": {"old": True}}),
                ),
            )
    legacy = call_errors.run_call_errors_pass(store, skill_texts={})
    assert legacy.ok == 1

    cadence = next(cad for cad in scheduler.CADENCES if cad.name == "call_patterns")
    assert cadence.interval_s == 7 * 24 * 3600

    now = datetime.now(UTC)
    first = call_patterns.run_call_patterns_pass(store, now=now)
    assert first.extra["legacy_rejection_families"] == legacy.ok
    assert first.extra["legacy_rejection_matches"] == legacy.ok
    assert first.extra["calls_scanned"] == 6
    assert first.extra["filed"] == 2
    assert first.extra["patterns"] == {"misuse": 1, "abandon": 1}
    digest = store.chunks.list_chunks_for_ref(first.extra["digest_id"])
    assert digest[0].chunk_kind == "memory_body"
    assert "scanned 6 calls" in digest[0].text

    with store.tx() as conn, conn.cursor(name="test_call_patterns_window") as cursor:
        cursor.execute(call_patterns._SCAN, (now - call_patterns.WINDOW, now))
        _, _, rejects, _ = call_patterns._detect(
            (call_patterns.Call(*row) for row in cursor), now
        )
        rows = conn.execute(
            "SELECT meta->>'call_cluster' FROM refs WHERE meta ? 'call_cluster'"
        ).fetchall()
        assert [cluster.fingerprint for cluster in rejects] == [row[0] for row in rows]
        pattern_ids = [
            int(row[0])
            for row in conn.execute(
                "SELECT ref_id FROM refs WHERE meta ? 'call_pattern'"
            )
        ]

    assert call_patterns.run_call_patterns_pass(store, now=now).claimed == 0
    with store.tx() as conn:
        conn.execute("UPDATE tool_calls SET ts = ts + interval '7 days'")
    repeated = call_patterns.run_call_patterns_pass(
        store, now=now + call_patterns.WINDOW
    )
    assert repeated.extra["filed"] == 0
    assert repeated.extra["bumped"] == 2
    for ref_id in pattern_ids:
        assert [row.chunk_kind for row in store.chunks.list_chunks_for_ref(ref_id)] == [
            "gripe_body",
            "gripe_comment",
        ]
        assert "origin-class:self-improvement" in {
            str(tag) for tag in store.tags_for(ref_id)
        }


def test_first_run_caps_new_gripes_and_counts_leftovers(store: Store) -> None:
    kinds = ("memory", "job", "gripe", "quest", "paper", "skill")
    assert len(kinds) == call_patterns.MAX_NEW_GRIPES + 1
    for index, kind in enumerate(kinds):
        for session in (f"s{index}a", f"s{index}b"):
            record_call(
                store,
                ToolCallRecord(
                    verb="put",
                    kind=kind,
                    input_keys=["kind", "args"],
                    outcome="error",
                    error_type="BadInput",
                    error_head=BAD_INPUT,
                    session_id=session,
                    seq=1,
                    arg_sample=arg_sample({"args": {}}),
                ),
            )
    record_call(
        store,
        ToolCallRecord(
            verb="get",
            kind="todo",
            input_keys=["id"],
            outcome="error",
            error_type="BadInput",
            error_head=BAD_INPUT,
            session_id="solo",
            seq=1,
            arg_sample=arg_sample({"args": {}}),
        ),
    )
    result = call_patterns.run_call_patterns_pass(store, now=datetime.now(UTC))
    assert result.extra["patterns"] == {"abandon": call_patterns.MAX_NEW_GRIPES + 1}
    assert result.extra["filed"] == call_patterns.MAX_NEW_GRIPES
    assert result.extra["capped"] == 1
    assert result.extra["below_threshold"] == {"abandon": 1}
    digest = store.chunks.list_chunks_for_ref(result.extra["digest_id"])
    assert "1 deferred by the per-run cap" in digest[0].text
    assert "1 below the filing threshold" in digest[0].text
