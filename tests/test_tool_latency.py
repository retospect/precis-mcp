"""Durable tool-call latency from the ``tool_calls`` ledger (gr479849):
the shared :func:`precis.health_checks.tool_latency` rollup, its
precis-status table and the two ``health_digest`` checks."""

from __future__ import annotations

from typing import Any

from precis import health_checks
from precis.alerts import list_open_alerts
from precis.workers.health_digest import (
    CheckResult,
    _endpoint_dark_check,
    _sync_alerts,
    _tool_latency_checks,
    check_fingerprint,
)


def _seed(
    store: Any,
    verb: str,
    kind: str | None,
    ms: list[int],
    *,
    age_s: int = 60,
    session_id: str | None = None,
) -> None:
    with store.pool.connection() as conn:
        for m in ms:
            conn.execute(
                "INSERT INTO tool_calls (ts, verb, kind, outcome, latency_ms, "
                "session_id) "
                "VALUES (now() - make_interval(secs => %s), %s, %s, 'ok', %s, "
                "%s)",
                (age_s, verb, kind, m, session_id),
            )
        conn.commit()


def _checks(store: Any) -> dict[str, Any]:
    """The check set keyed by alert fingerprint: ``tool_latency`` when all
    pairs are within budget, ``tool_latency/<verb>/<kind>`` per breaching
    pair."""
    with store.pool.connection() as conn:
        return {check_fingerprint(c): c for c in _tool_latency_checks(conn)}


def test_budget_override_beats_default() -> None:
    assert health_checks.tool_latency_budget_ms("get", "gripe") == (
        health_checks.TOOL_LATENCY_BUDGET_MS
    )
    assert (
        health_checks.tool_latency_budget_ms("get", "perplexity-research")
        == (health_checks.TOOL_LATENCY_BUDGET_OVERRIDES_MS["perplexity-research"])
    )


def test_draft_writes_have_a_pair_budget() -> None:
    assert health_checks.tool_latency_budget_ms("edit", "draft") == 400_000
    assert health_checks.tool_latency_budget_ms("put", "draft") == 400_000
    assert health_checks.tool_latency_budget_ms("get", "draft") == (
        health_checks.TOOL_LATENCY_BUDGET_MS
    )


def test_rollup_reads_window_and_baseline(store) -> None:
    _seed(store, "get", "paper", [10] * 19 + [1000])
    _seed(store, "search", None, [5])
    _seed(store, "get", "paper", [100] * 10, age_s=7200)  # baseline only
    with store.pool.connection() as conn:
        rows = health_checks.tool_latency(conn, baseline_s=86400)
        plain = health_checks.tool_latency(conn)
    by = {(t.verb, t.kind): t for t in rows}
    paper = by[("get", "paper")]
    assert (paper.calls, paper.p50_ms, paper.second_slowest_ms) == (20, 10, 10)
    assert paper.p95_ms > 10 and paper.baseline_calls == 10
    assert paper.baseline_p95_ms == 100
    assert by[("search", "-")].calls == 1
    assert rows[0].verb == "get"  # slowest p95 first
    assert {(t.verb, t.kind) for t in plain} == set(by)
    assert all(t.baseline_calls == 0 for t in plain)


def test_slow_verb_over_budget_turns_check_red(store) -> None:
    budget = health_checks.TOOL_LATENCY_BUDGET_MS
    _seed(store, "search", "memory", [budget * 2] * 12)
    c = _checks(store)["tool_latency/search/memory"]
    assert c.status == "stale" and c.is_finding
    assert "search/memory" in c.detail and "budget" in c.detail


def test_one_cold_call_does_not_turn_check_red(store) -> None:
    """r37's first eval: 11 fast get/skill calls plus one 36 s precis-status
    just after a restart read p95 16.9 s. One outlier is not a slow MCP;
    a second slow call is."""
    _seed(store, "get", "skill", [50] * 11 + [36_000])
    assert _checks(store)["tool_latency"].status == "ok"
    _seed(store, "get", "skill", [36_000])
    assert _checks(store)["tool_latency/get/skill"].status == "stale"


def test_under_budget_or_too_few_calls_is_green(store) -> None:
    budget = health_checks.TOOL_LATENCY_BUDGET_MS
    _seed(store, "search", "memory", [budget // 2] * 12)
    _seed(store, "get", "skill", [budget * 3] * 3)  # under the call floor
    checks = _checks(store)
    assert checks["tool_latency"].status == "ok"
    assert checks["tool_latency_regressed"].status == "ok"


def test_each_breaching_pair_gets_its_own_finding(store) -> None:
    """gr728789: the budget finding fans out per pair — each pairing's
    alert/tracker is separate, so a rotating chronic flap accumulates a
    per-pairing history instead of one alert whose body names whatever
    breached this hour."""
    budget = health_checks.TOOL_LATENCY_BUDGET_MS
    _seed(store, "put", "finding", [budget * 2] * 12)
    _seed(store, "search", "taxon", [budget * 2] * 12)
    checks = _checks(store)
    over = {fp: c for fp, c in checks.items() if fp.startswith("tool_latency/")}
    assert set(over) == {"tool_latency/put/finding", "tool_latency/search/taxon"}
    assert all(c.status == "stale" and c.is_finding for c in over.values())
    assert "put/finding" in over["tool_latency/put/finding"].detail
    assert "taxon" not in over["tool_latency/put/finding"].detail
    assert "taxon" in over["tool_latency/search/taxon"].detail


def test_pair_alerts_raise_and_resolve_per_pairing(store) -> None:
    """Each pairing dedups and resolves under its own fingerprint: one
    pair going quiet resolves only its alert, the other stays open."""
    budget = health_checks.TOOL_LATENCY_BUDGET_MS
    _seed(store, "put", "finding", [budget * 2] * 12)
    _seed(store, "search", "taxon", [budget * 2] * 12)
    with store.pool.connection() as conn:
        checks = _tool_latency_checks(conn)
    _sync_alerts(store, checks)

    def _open_infra_fps() -> set[str]:
        return {
            str(a["fingerprint"])
            for a in list_open_alerts(store)
            if a["source"] == "watchdog:infra"
        }

    assert _open_infra_fps() == {
        "tool_latency/put/finding",
        "tool_latency/search/taxon",
    }

    # search/taxon goes quiet; the put/finding alert must stay open.
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM tool_calls WHERE kind = 'taxon'")
        conn.commit()
    with store.pool.connection() as conn:
        checks = _tool_latency_checks(conn)
    _sync_alerts(store, checks)
    assert _open_infra_fps() == {"tool_latency/put/finding"}


def test_finding_detail_carries_the_endpoint_and_overlap_evidence(store) -> None:
    """gr728789's ask: the per-pair finding's detail shows the call-log
    breakdown by *serving endpoint* (off the server-minted ``session_id``
    — one endpoint slow vs all separates a serving-side problem from the
    pair's own path), plus the p95 of other pairs' calls that overlapped
    the slow ones (concurrent traffic fast → the pair's own handler
    path; slow → a shared-resource wait) — and names how many other
    pairs breached the same hour."""
    budget = health_checks.TOOL_LATENCY_BUDGET_MS
    _seed(
        store,
        "put",
        "finding",
        [budget * 2] * 12,
        age_s=120,
        session_id="maple-4242-abcdef0123",
    )
    # Other-pair calls whose ts lands inside the slow calls' inferred
    # spans (``ts − latency_ms .. ts``) — concurrent traffic that stayed
    # fast.
    _seed(store, "get", "skill", [100] * 12, age_s=130)
    _seed(store, "search", "taxon", [budget * 2] * 12)
    detail = _checks(store)["tool_latency/put/finding"].detail
    assert "by endpoint: maple p95" in detail
    assert "taxon" not in detail
    assert "concurrent others p95 0.1s n=12" in detail
    assert "1 other pair(s) also over" in detail


def test_endpoint_breakdown_labels_the_serving_endpoint(store) -> None:
    """The endpoint label comes off the server-minted ``session_id``
    head — ``[wt-<tree>-]<host>-<pid>-<uuid>`` → ``[wt-<tree>-]<host>``,
    ``<host>-st:…`` → ``<host>`` — and a sessionless call (CLI /
    in-process dispatch) is ``inproc``."""
    with store.pool.connection() as conn:
        for sid in (
            "maple-4242-abcdef0123",
            "wt-branch-birch-9-deadbeef00",
            "maple-st:anon@290000",
            None,
        ):
            conn.execute(
                "INSERT INTO tool_calls (ts, verb, kind, outcome, "
                "latency_ms, session_id) VALUES (now(), 'get', 'skill', "
                "'ok', 10, %s)",
                (sid,),
            )
        conn.commit()
        eps = health_checks.tool_latency_by_endpoint(conn, "get", "skill")
    assert {(e.label, e.calls) for e in eps} == {
        ("maple", 2),
        ("wt-branch-birch", 1),
        ("inproc", 1),
    }


def test_overlap_p95_of_concurrent_other_pairs(store) -> None:
    """``tool_latency_overlap`` measures other pairs' calls finishing
    inside the over-line calls' spans: fast concurrent traffic stays
    small; a call outside every slow span is not counted; no overlap →
    ``None``."""
    budget = health_checks.TOOL_LATENCY_BUDGET_MS
    _seed(store, "put", "finding", [budget * 2] * 12, age_s=120)
    _seed(store, "get", "skill", [100] * 12, age_s=130)  # inside the spans
    _seed(store, "get", "skill", [100] * 5, age_s=600)  # before them
    _seed(store, "put", "finding", [50] * 3, age_s=130)  # same pair — out
    with store.pool.connection() as conn:
        overlap = health_checks.tool_latency_overlap(
            conn, "put", "finding", line_ms=budget
        )
        no_overlap = health_checks.tool_latency_overlap(
            conn, "put", "finding", line_ms=budget * 10
        )
    assert overlap is not None
    assert (overlap.calls, overlap.p95_ms) == (12, 100)
    assert no_overlap is None


def test_pair_detail_breakdown_failure_keeps_the_shared_conn_alive(
    store, monkeypatch
) -> None:
    """A SQL error inside the breakdown query is contained by a
    savepoint: the finding still renders (without the breakdown), and
    the shared connection stays usable — ``endpoint_dark`` and the next
    pair's breakdown run on the same conn. Without the savepoint the
    caught exception would still leave the transaction aborted."""
    budget = health_checks.TOOL_LATENCY_BUDGET_MS
    _seed(store, "put", "finding", [budget * 2] * 12, session_id="maple-1-abc")
    _seed(store, "search", "taxon", [budget * 2] * 12)

    def _boom(conn: Any, verb: str, kind: str, **kw: Any) -> Any:
        conn.execute("SELECT no_such_column FROM tool_calls")
        raise AssertionError("unreachable")

    monkeypatch.setattr(health_checks, "tool_latency_by_endpoint", _boom)
    with store.pool.connection() as conn:
        checks = _tool_latency_checks(conn)
        finding = next(
            c for c in checks if check_fingerprint(c) == "tool_latency/put/finding"
        )
        assert finding.status == "stale"
        assert "by endpoint" not in finding.detail
        # The transaction survived the failed query — an aborted
        # transaction would raise on the next statement instead.
        assert conn.execute("SELECT 1").fetchone() == (1,)
        assert _endpoint_dark_check(conn).status != "unknown"


def test_pair_alert_title_uses_the_instance_fingerprint(store) -> None:
    """Two pair-alerts must not read as duplicates: the title headlines
    the data-derived fingerprint ``tool_latency/<verb>/<kind>``, not the
    shared fixed check name ``tool_latency``."""
    budget = health_checks.TOOL_LATENCY_BUDGET_MS
    _seed(store, "put", "finding", [budget * 2] * 12)
    _seed(store, "search", "taxon", [budget * 2] * 12)
    with store.pool.connection() as conn:
        checks = _tool_latency_checks(conn)
    _sync_alerts(store, checks)
    titles = {
        a["fingerprint"]: a["title"]
        for a in list_open_alerts(store)
        if a["source"] == "watchdog:infra"
    }
    assert titles == {
        "tool_latency/put/finding": "[infra] tool_latency/put/finding stale",
        "tool_latency/search/taxon": "[infra] tool_latency/search/taxon stale",
    }


def test_fixed_name_alert_title_keeps_the_check_name(store) -> None:
    """A pinned fixed-name check's fingerprint can be a full alert id
    (``graph_garden``'s pin is ``watchdog:cadence/graph_garden``) — the
    alert title keeps the check name; only a data-derived finding
    headlines its instance fingerprint."""
    _sync_alerts(
        store, [CheckResult("cadence", "graph_garden", "stale", "overdue", "warn")]
    )
    [alert] = [a for a in list_open_alerts(store) if a["source"] == "watchdog:cadence"]
    assert alert["fingerprint"] == "watchdog:cadence/graph_garden"
    assert alert["title"] == "[cadence] graph_garden stale"


def test_endpoint_breakdown_rolls_null_and_dash_kind_together(store) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO tool_calls (ts, verb, kind, outcome, latency_ms, "
            "session_id) VALUES (now(), 'get', NULL, 'ok', 10, "
            "'maple-1-abc')"
        )
        conn.execute(
            "INSERT INTO tool_calls (ts, verb, kind, outcome, latency_ms, "
            "session_id) VALUES (now(), 'get', '-', 'ok', 20, "
            "'birch-2-def')"
        )
        conn.commit()
        eps = health_checks.tool_latency_by_endpoint(conn, "get", "-")
    assert {(e.label, e.calls) for e in eps} == {("maple", 1), ("birch", 1)}


def test_p95_doubled_against_the_week_flags_regression(store) -> None:
    _seed(store, "get", "todo", [500] * 35, age_s=86400)
    _seed(store, "get", "todo", [2000] * 12)  # whole hour shifted
    _seed(store, "get", "memory", [20] * 35, age_s=86400)
    _seed(store, "get", "memory", [80] * 12)  # doubled, under the 1 s floor
    c = _checks(store)["tool_latency_regressed"]
    assert c.status == "stale"
    assert "get/todo" in c.detail and "get/memory" not in c.detail


def test_sparse_baseline_cannot_flag_regression(store) -> None:
    """gr542156's flap: put/fleet's week held only 10 calls at ~0 ms, so
    a 6 s hour read as "more than doubled". Under 30 baseline calls the
    pair is not judged, however slow the hour."""
    _seed(store, "put", "fleet", [10] * 10, age_s=86400)
    _seed(store, "put", "fleet", [6000] * 10)
    assert _checks(store)["tool_latency_regressed"].status == "ok"


def test_one_slow_call_over_a_dense_zero_baseline_is_green(store) -> None:
    """A dense but near-zero baseline still cannot be carried by one
    slowish call: the second-slowest call must clear the line too."""
    _seed(store, "put", "fleet", [10] * 40, age_s=86400)
    _seed(store, "put", "fleet", [10] * 9 + [6000])
    assert _checks(store)["tool_latency_regressed"].status == "ok"


def test_straggler_tail_over_a_normal_median_is_green(store) -> None:
    """gr646231: get/job n=22, week p95 0.5 s, two 6 s stragglers. The p95
    and second-slowest both clear the line but the median is normal."""
    _seed(store, "get", "job", [100] * 38 + [500] * 2, age_s=86400)
    _seed(store, "get", "job", [100] * 20 + [6000] * 2)
    assert _checks(store)["tool_latency_regressed"].status == "ok"


def test_regression_needs_the_absolute_margin(store) -> None:
    """Doubling a dense ~0 ms baseline to under 1 s stays green: once
    the ratio term collapses, the line is baseline + 1 s."""
    _seed(store, "get", "gripe", [10] * 40, age_s=86400)
    _seed(store, "get", "gripe", [600] * 10)
    assert _checks(store)["tool_latency_regressed"].status == "ok"


def test_tiny_hour_sample_cannot_flag_regression(store) -> None:
    """gr798548: put/memory's hour held 7 calls — p95, second-slowest and
    median all cleared the bars against a 3.6 s week, but under 10 calls
    the hour p95 is the max in disguise. The pair is not judged."""
    _seed(store, "put", "memory", [3600] * 40, age_s=86400)
    _seed(store, "put", "memory", [8000] * 6 + [19400])
    assert _checks(store)["tool_latency_regressed"].status == "ok"


def test_fast_pair_tail_noise_under_the_median_floor_is_green(store) -> None:
    """gr798548's link/todo shape: week p95 0.2 s, hour p95 2.4 s on two
    slow calls with a 0.3 s median. The median cleared the bare week p95
    but not the 1 s floor — a regression must move the typical call by a
    felt amount, not just past a near-zero baseline."""
    _seed(store, "link", "todo", [200] * 40, age_s=86400)
    _seed(store, "link", "todo", [300] * 9 + [1500, 2000, 2900])
    assert _checks(store)["tool_latency_regressed"].status == "ok"


def test_whole_distribution_shift_on_a_fast_pair_still_flags(store) -> None:
    """The median floor must not neuter the check: a fast pair whose
    typical call genuinely slowed past it (week p95 0.2 s, the hour all
    1.5 s) is a real regression."""
    _seed(store, "link", "todo", [200] * 40, age_s=86400)
    _seed(store, "link", "todo", [1500] * 12)
    c = _checks(store)["tool_latency_regressed"]
    assert c.status == "stale" and "link/todo" in c.detail


def test_status_table_is_durable_across_renders(store) -> None:
    """The rows come from the ledger, so a second render (a restarted
    process) shows the same numbers."""
    from precis.handlers import skill as skill_mod

    _seed(store, "get", "paper", [10, 20, 30, 40])
    first = skill_mod._render_tool_latency(store)
    assert first == skill_mod._render_tool_latency(store)
    out = "\n".join(first)
    assert "4 calls, 0 errors, 1 verb/kind pair(s)" in out
    assert "get/paper" in out
    assert skill_mod._render_tool_latency(None) == [
        "_stateless build — no tool_calls ledger to read_"
    ]
