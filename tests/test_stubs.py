"""The "papers we still need to get" backlog.

Two layers:

- store engine (``Store.stub_backlog``): the stub predicate
  (``pdf_sha256 IS NULL`` + an external id), the latest-fetcher-event
  join, the ``awaiting`` filter, and the one-line ``state`` summary.
- dispatch (``search(view='stubs')``): routing, rendering, the ``q=`` /
  ``since=`` / ``until=`` / ref-id filters (gr608580), paper-only —
  end to end through ``runtime.dispatch``.

Shared by ``precis stubs`` (CLI) and the MCP view, so this guards both
(the stub surfaces; ``store/_stub_predicate.py``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from precis.mcpd.verbcall import render_verb
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.types import Tag
from precis.utils import handle_registry
from tests.hintcheck import assert_hints_round_trip


def _pa(ref_id: int) -> str:
    """The universal paper record handle for ``ref_id`` (e.g. ``pa5``)."""
    return handle_registry.format_handle("paper", ref_id)


def _stub(
    store: Store,
    *,
    cite_key: str,
    doi: str | None = None,
    arxiv: str | None = None,
) -> int:
    """A paper ref with no PDF and the given external id(s)."""
    ref = store.insert_ref(kind="paper", slug=cite_key, title="X", meta={})
    with store.pool.connection() as conn:
        if doi is not None:
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                "VALUES (%s, 'doi', %s, 'manual')",
                (ref.id, doi),
            )
        if arxiv is not None:
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
                "VALUES (%s, 'arxiv', %s, 'manual')",
                (ref.id, arxiv),
            )
    return ref.id


def _ds_stub(
    store: Store,
    *,
    cite_key: str,
    part_lcsc: str = "",
    title: str = "X",
) -> int:
    """A bodiless datasheet stub (gr520099): no PDF, no fetchable id —
    the manual-fill shape ``put(args={'stub': True})`` mints."""
    ref = store.insert_ref(
        kind="datasheet",
        slug=cite_key,
        title=title,
        meta={"part_lcsc": part_lcsc} if part_lcsc else {},
    )
    return ref.id


def _mark_held(store: Store, ref_id: int) -> None:
    sha = f"{ref_id:064d}"
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO pdfs (pdf_sha256, content_hash, page_count, "
            "size_bytes, storage_path) VALUES (%s, %s, 1, 100, '/tmp/held') "
            "ON CONFLICT (pdf_sha256) DO NOTHING",
            (sha, sha),
        )
        conn.execute(
            "UPDATE refs SET pdf_sha256 = %s WHERE ref_id = %s",
            (sha, ref_id),
        )


def _fetch_event(
    store: Store,
    ref_id: int,
    event: str,
    *,
    hours_ago: float,
    payload: str = "{}",
    source: str = "fetcher:unpaywall",
) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO ref_events (ref_id, source, event, payload, ts) "
            "VALUES (%s, %s, %s, %s::jsonb, "
            "        now() - make_interval(hours => %s))",
            (ref_id, source, event, payload, hours_ago),
        )


def _acquire_flag(store: Store, ref_id: int, value: str) -> None:
    """Set an acquisition-provenance OPEN flag (as /papers-needed does)."""
    store.add_tag(ref_id, Tag.open(value))


def _set_prio(store: Store, ref_id: int, prio: int) -> None:
    """Stamp ``refs.prio`` directly (as the ``stub_rank`` pass would)."""
    with store.pool.connection() as conn:
        conn.execute("UPDATE refs SET prio = %s WHERE ref_id = %s", (prio, ref_id))
        conn.commit()


# ── store engine: stub_backlog ──────────────────────────────────────


def test_stub_backlog_empty(store: Store) -> None:
    assert store.stub_backlog() == []


def test_stub_backlog_lists_stub_with_external_id(store: Store) -> None:
    rid = _stub(store, cite_key="smith2024a", doi="10.1/x")
    rows = store.stub_backlog()
    assert [r["ref_id"] for r in rows] == [rid]
    assert rows[0]["identifier"] == "10.1/x"
    assert rows[0]["cite_key"] == "smith2024a"
    assert rows[0]["state"] == "awaiting fetch (never tried)"


def test_stub_backlog_excludes_held_paper(store: Store) -> None:
    held = _stub(store, cite_key="held2024", doi="10.1/held")
    _mark_held(store, held)
    want = _stub(store, cite_key="want2024", doi="10.1/want")
    assert [r["ref_id"] for r in store.stub_backlog()] == [want]


def test_stub_backlog_excludes_paper_without_external_id(store: Store) -> None:
    # A pdf-less paper with only a cite_key isn't fetchable → not a stub.
    store.insert_ref(kind="paper", slug="noid2024", title="X", meta={})
    with_id = _stub(store, cite_key="hasid2024", arxiv="2401.00001")
    rows = store.stub_backlog()
    assert [r["ref_id"] for r in rows] == [with_id]
    assert rows[0]["identifier"] == "arxiv:2401.00001"


def test_stub_backlog_state_reflects_latest_event(store: Store) -> None:
    rid = _stub(store, cite_key="oa2024", doi="10.1/oa")
    _fetch_event(store, rid, "fetch_failed", hours_ago=48)
    _fetch_event(store, rid, "no_oa_version", hours_ago=1)
    rows = store.stub_backlog()
    assert rows[0]["state"] == "no OA version available"


def test_stub_backlog_actionable_event_beats_later_no_oa_in_same_pass(
    store: Store,
) -> None:
    # gripe: within ONE cascade pass, an identifier-route fetch_failed (a
    # known green copy exists, the download just blipped) must not be masked
    # by a later aggregator no_oa_version (e.g. a paid-cache miss run last).
    # Reporting "no OA version available" there was false and nearly sent an
    # operator to pay a publisher for a free arXiv paper.
    rid = _stub(store, cite_key="green2015", arxiv="1504.03028")
    _fetch_event(
        store,
        rid,
        "fetch_failed",
        hours_ago=1,
        source="fetcher:arxiv",
        payload=(
            '{"url": "https://arxiv.org/pdf/1504.03028.pdf", '
            '"error": "_ssl.c:993: The handshake operation timed out"}'
        ),
    )
    # Runs later in the SAME pass (same hour), overwrites the latest-row view.
    _fetch_event(
        store, rid, "no_oa_version", hours_ago=1, source="fetcher:openalex_content"
    )
    rows = store.stub_backlog()
    assert rows[0]["last_event"] == "fetch_failed"
    assert rows[0]["last_source"] == "fetcher:arxiv"
    assert rows[0]["state"] != "no OA version available"


def test_stub_backlog_state_surfaces_failure_reason(store: Store) -> None:
    # A fetch_failed whose payload carries the attempted URL + httpx error
    # should render the concrete why (host + HTTP status), not a bare
    # "fetch_failed" — so /papers-needed shows "mdpi.com 403" at a glance.
    rid = _stub(store, cite_key="mdpi2023", doi="10.3390/x")
    _fetch_event(
        store,
        rid,
        "fetch_failed",
        hours_ago=1,
        source="fetcher:s2",
        payload=(
            '{"url": "https://www.mdpi.com/2227-9040/11/9/486/pdf?version=1", '
            "\"error\": \"Client error '403 Forbidden' for url 'x'\"}"
        ),
    )
    rows = store.stub_backlog()
    assert rows[0]["state"] == "fetch failed: mdpi.com 403 — will retry in 24h"


def test_stub_backlog_awaiting_filters_recent_attempts(store: Store) -> None:
    fresh = _stub(store, cite_key="fresh2024", doi="10.1/fresh")
    _fetch_event(store, fresh, "no_oa_version", hours_ago=1)  # tried recently
    stale = _stub(store, cite_key="stale2024", doi="10.1/stale")
    _fetch_event(store, stale, "no_oa_version", hours_ago=30)  # >24h ago
    never = _stub(store, cite_key="never2024", doi="10.1/never")  # never tried

    awaiting = {r["ref_id"] for r in store.stub_backlog(awaiting=True)}
    assert awaiting == {stale, never}
    assert fresh not in awaiting


def _passes(store: Store, ref_id: int, event: str, hours_ago: list[float]) -> None:
    """One fetch pass per entry, two cascade legs each (one hour-bucket)."""
    for h in hours_ago:
        _fetch_event(store, ref_id, event, hours_ago=h, source="fetcher:unpaywall")
        _fetch_event(store, ref_id, event, hours_ago=h, source="fetcher:openalex")


def test_stub_backlog_no_oa_lists_only_exhausted_stubs(store: Store) -> None:
    # gr453859: the manual-retrieval list = NO_OA_MIN_PASSES passes, every
    # fetcher event no_oa_version. Legs of one pass count once.
    exhausted = _stub(store, cite_key="paywalled1970", doi="10.1/paywalled")
    _passes(store, exhausted, "no_oa_version", [100, 50, 3])
    two_passes = _stub(store, cite_key="twopass2020", doi="10.1/two")
    _passes(store, two_passes, "no_oa_version", [50, 3])
    had_failure = _stub(store, cite_key="failed2020", doi="10.1/failed")
    _passes(store, had_failure, "no_oa_version", [100, 50])
    _fetch_event(store, had_failure, "fetch_failed", hours_ago=3)
    _stub(store, cite_key="never2020", doi="10.1/never")

    rows = store.stub_backlog(no_oa=True)
    assert [r["ref_id"] for r in rows] == [exhausted]
    assert rows[0]["identifier"] == "10.1/paywalled"
    assert len(store.stub_backlog()) == 4
    assert store.stub_backlog_count(no_oa=True) == 1
    assert store.stub_backlog_count() == 4


def test_stub_backlog_awaiting_excludes_the_cooled_bucket(store: Store) -> None:
    # gr453859 (b): a cooled stub is not "awaiting" — the pending view and
    # its count leave it out — while the plain backlog still lists it (it
    # stays claimable on its monthly backoff; no terminal state).
    cooled = _stub(store, cite_key="cooled1970", doi="10.1/cooled")
    _passes(store, cooled, "no_oa_version", [100, 50, 30])
    two_passes = _stub(store, cite_key="two2020", doi="10.1/two")
    _passes(store, two_passes, "no_oa_version", [50, 30])
    never = _stub(store, cite_key="never2020", doi="10.1/never")

    awaiting = {r["ref_id"] for r in store.stub_backlog(awaiting=True)}
    assert awaiting == {two_passes, never}
    assert store.stub_backlog_count(awaiting=True) == 2
    assert {r["ref_id"] for r in store.stub_backlog()} == {cooled, two_passes, never}
    assert store.stub_backlog_count() == 3


def test_manual_retrieval_list_is_the_cooled_bucket_newest_first(store: Store) -> None:
    # gr453859 (c): the buy-list — DOI, title, year, cites — newest request
    # first, restricted to the cooled no-OA bucket.
    older = _stub(store, cite_key="older1999", doi="10.1/older")
    newer = _stub(store, cite_key="newer2005", doi="10.1/newer")
    _passes(store, older, "no_oa_version", [100, 50, 3])
    _passes(store, newer, "no_oa_version", [80, 40, 2])
    pending = _stub(store, cite_key="pending2020", doi="10.1/pending")
    _passes(store, pending, "no_oa_version", [50, 3])
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET title = 'Older paper', year = 1999, "
            "meta = meta || '{\"s2_citation_count\": 1200}'::jsonb, "
            "created_at = now() - interval '10 days' WHERE ref_id = %s",
            (older,),
        )
        conn.execute(
            "UPDATE refs SET title = 'Newer paper', year = 2005, "
            'meta = meta || \'{"openalex": {"cited_by_count": 7}}\'::jsonb, '
            "created_at = now() - interval '1 day' WHERE ref_id = %s",
            (newer,),
        )
        conn.commit()

    rows = store.manual_retrieval_list()
    assert [r["ref_id"] for r in rows] == [newer, older]
    assert rows[0]["doi"] == "10.1/newer"
    assert (rows[0]["title"], rows[0]["year"], rows[0]["cites"]) == (
        "Newer paper",
        2005,
        7,
    )
    assert (rows[1]["title"], rows[1]["year"], rows[1]["cites"]) == (
        "Older paper",
        1999,
        1200,
    )
    assert rows[1]["passes"] == 3
    assert rows[0]["requested"]
    assert store.manual_retrieval_list(limit=1)[0]["ref_id"] == newer
    assert store.manual_retrieval_list(limit=1, offset=1)[0]["ref_id"] == older


def test_manual_retrieval_list_drops_promoted_and_retracted(store: Store) -> None:
    held = _stub(store, cite_key="held1980", doi="10.1/held")
    _passes(store, held, "no_oa_version", [100, 50, 3])
    _mark_held(store, held)
    retracted = _stub(store, cite_key="retracted1980", doi="10.1/retracted")
    _passes(store, retracted, "no_oa_version", [100, 50, 3])
    store.set_retraction_status(retracted, status="retracted")
    assert store.manual_retrieval_list() == []
    assert store.stub_backlog_count(no_oa=True) == 0


def test_stub_backlog_limit(store: Store) -> None:
    for i in range(5):
        _stub(store, cite_key=f"p{i}2024", doi=f"10.1/{i}")
    assert len(store.stub_backlog(limit=2)) == 2


def test_stub_backlog_ungettable_both_routes_sink_to_back(store: Store) -> None:
    # A is the oldest request (would normally sort first), but it's been
    # marked unreachable via BOTH manual routes — so it sinks to the back.
    a = _stub(store, cite_key="a2024", doi="10.1/a")
    b = _stub(store, cite_key="b2024", doi="10.1/b")
    c = _stub(store, cite_key="c2024", doi="10.1/c")
    _acquire_flag(store, a, "cant-get-uol")
    _acquire_flag(store, a, "cant-get-scholar")
    order = [r["ref_id"] for r in store.stub_backlog()]
    assert order == [b, c, a]


def test_stub_backlog_single_route_flag_keeps_position(store: Store) -> None:
    # Only one route tried (UoL) — not enough to deprioritize; the oldest
    # stub keeps its front-of-list position.
    a = _stub(store, cite_key="a2024", doi="10.1/a")
    b = _stub(store, cite_key="b2024", doi="10.1/b")
    _acquire_flag(store, a, "cant-get-uol")
    order = [r["ref_id"] for r in store.stub_backlog()]
    assert order == [a, b]


def test_stub_backlog_is_book_flag_sinks_to_back(store: Store) -> None:
    # A book isn't a paper we chase through the OA fetcher — flagging it
    # is-book sinks the oldest stub to the back on its own.
    a = _stub(store, cite_key="a2024", doi="10.1/a")
    b = _stub(store, cite_key="b2024", doi="10.1/b")
    c = _stub(store, cite_key="c2024", doi="10.1/c")
    _acquire_flag(store, a, "is-book")
    order = [r["ref_id"] for r in store.stub_backlog()]
    assert order == [b, c, a]


def test_stub_backlog_tolerates_duplicate_same_kind_identifiers(store: Store) -> None:
    # The ref_identifiers PK is (id_kind, id_value), so a ref may carry >1
    # identifier of the same kind. The backlog's per-kind scalar subqueries
    # must not assume uniqueness — a bare scalar subquery over duplicates
    # raises CardinalityViolation and 500s /papers-needed (regression).
    rid = _stub(store, cite_key="dup2024", doi="10.1/dup")
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
            "VALUES (%s, 'cite_key', 'dup2024-alt', 'manual')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
            "VALUES (%s, 'doi', '10.1/dup-alt', 'manual')",
            (rid,),
        )
    rows = store.stub_backlog()  # must not raise
    assert [r["ref_id"] for r in rows] == [rid]
    # MIN() picks a deterministic single value per kind.
    assert rows[0]["cite_key"] == "dup2024"
    assert rows[0]["identifier"] == "10.1/dup"


# ── store engine: retraction exclusion ────────────────────────────────


def test_stub_backlog_excludes_retracted(store: Store) -> None:
    # A stub already stamped retracted has nothing worth fetching an OA
    # copy for — it must drop out of the backlog entirely, not just get
    # deprioritized.
    retracted = _stub(store, cite_key="retracted2024", doi="10.1/retracted")
    store.set_retraction_status(retracted, status="retracted")
    want = _stub(store, cite_key="want2024b", doi="10.1/wantb")
    assert [r["ref_id"] for r in store.stub_backlog()] == [want]


def test_stub_backlog_keeps_null_retraction_status(store: Store) -> None:
    # NULL == never checked — the state every stub starts in — must stay
    # eligible so the fetch-time gate actually gets a chance to check it.
    unchecked = _stub(store, cite_key="unchecked2024", doi="10.1/unchecked")
    assert [r["ref_id"] for r in store.stub_backlog()] == [unchecked]


def test_stub_backlog_keeps_non_retracted_statuses(store: Store) -> None:
    # 'corrected' / 'expression_of_concern' are informational, not a
    # fetch-blocker — only the exact 'retracted' literal excludes.
    corrected = _stub(store, cite_key="corrected2024", doi="10.1/corrected")
    store.set_retraction_status(corrected, status="corrected")
    concern = _stub(store, cite_key="concern2024", doi="10.1/concern")
    store.set_retraction_status(concern, status="expression_of_concern")
    rows = {r["ref_id"] for r in store.stub_backlog()}
    assert rows == {corrected, concern}


def test_stub_backlog_count_excludes_retracted(store: Store) -> None:
    retracted = _stub(store, cite_key="cnt_retracted2024", doi="10.1/cntretracted")
    store.set_retraction_status(retracted, status="retracted")
    _stub(store, cite_key="cnt_want2024", doi="10.1/cntwant")
    assert store.stub_backlog_count() == 1


def test_stub_backlog_excludes_junk_verdict(store: Store) -> None:
    """gr520915: a JUNK-verdict stub has no PDF worth chasing — it
    drops out of the backlog like a retracted row."""
    junk = _stub(store, cite_key="junk2024", doi="10.1/junk")
    keep = _stub(store, cite_key="keep2024x", doi="10.1/keepx")
    store.add_tag(junk, Tag.closed("JUNK", "junk"))
    assert [r["ref_id"] for r in store.stub_backlog()] == [keep]
    assert store.stub_backlog_count() == 1


def test_stub_backlog_expired_junk_verdict_does_not_exclude(
    store: Store,
) -> None:
    """A lapsed JUNK verdict is inert — the exclusion leg carries
    ``build_tag_filter``'s TTL clause, so an expired tag row stays for
    audit without keeping the stub out of the backlog."""
    lapsed = _stub(store, cite_key="lapsed2024", doi="10.1/lapsed")
    store.add_tag(
        lapsed,
        Tag.closed("JUNK", "junk"),
        expires_at=datetime.now(UTC) - timedelta(hours=1),
    )
    assert [r["ref_id"] for r in store.stub_backlog()] == [lapsed]
    assert store.stub_backlog_count() == 1


# ── store engine: id_kinds / sort (Part 2) ───────────────────────────


def test_stub_backlog_id_kinds_doi_only_excludes_other_kinds(store: Store) -> None:
    doi_only = _stub(store, cite_key="doi2024", doi="10.1/doi")
    _stub(store, cite_key="arxiv2024", arxiv="2401.00002")
    rows = store.stub_backlog(id_kinds=("doi",))
    assert [r["ref_id"] for r in rows] == [doi_only]


def test_stub_backlog_id_kinds_doi_only_excludes_s2_only(store: Store) -> None:
    doi_only = _stub(store, cite_key="doi2024b", doi="10.1/doib")
    ref = store.insert_ref(kind="paper", slug="s2only2024", title="X", meta={})
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
            "VALUES (%s, 's2', 's2abc', 'manual')",
            (ref.id,),
        )
    rows = store.stub_backlog(id_kinds=("doi",))
    assert [r["ref_id"] for r in rows] == [doi_only]


def test_stub_backlog_sort_last_tried_never_tried_first(store: Store) -> None:
    # `tried` was attempted recently; `never` has no fetcher event at all.
    # oldest-request-first would put `tried` on top (created first); the
    # last-tried sort must put the never-attempted one on top instead.
    tried = _stub(store, cite_key="tried2024", doi="10.1/tried")
    _fetch_event(store, tried, "no_oa_version", hours_ago=1)
    never = _stub(store, cite_key="never2024b", doi="10.1/neverb")
    order = [r["ref_id"] for r in store.stub_backlog(sort="last-tried")]
    assert order == [never, tried]


def test_stub_backlog_sort_last_tried_orders_by_oldest_attempt(store: Store) -> None:
    a = _stub(store, cite_key="a2024b", doi="10.1/ab")
    b = _stub(store, cite_key="b2024b", doi="10.1/bb")
    _fetch_event(store, a, "no_oa_version", hours_ago=1)  # tried 1h ago
    _fetch_event(store, b, "no_oa_version", hours_ago=5)  # tried 5h ago (older)
    order = [r["ref_id"] for r in store.stub_backlog(sort="last-tried")]
    assert order == [b, a]  # longest-since-tried first


def test_stub_backlog_sort_default_unchanged(store: Store) -> None:
    # Omitting id_kinds/sort reproduces the original oldest-request-first
    # behavior — default args must not shift existing callers.
    a = _stub(store, cite_key="a2024c", doi="10.1/ac")
    b = _stub(store, cite_key="b2024c", arxiv="2401.00003")
    assert [r["ref_id"] for r in store.stub_backlog()] == [a, b]


# ── store engine: prio ordering (stub_rank consumers) ────────────────


def test_stub_backlog_row_carries_prio(store: Store) -> None:
    rid = _stub(store, cite_key="prio2024", doi="10.1/prio")
    assert store.stub_backlog()[0]["prio"] is None
    _set_prio(store, rid, 3)
    assert store.stub_backlog()[0]["prio"] == 3


def test_stub_backlog_orders_by_prio_ascending(store: Store) -> None:
    # 1=hottest .. 10=coldest — beats the default oldest-request tiebreak.
    cold = _stub(store, cite_key="prio_cold2024", doi="10.1/priocold")
    hot = _stub(store, cite_key="prio_hot2024", doi="10.1/priohot")
    mid = _stub(store, cite_key="prio_mid2024", doi="10.1/priomid")
    _set_prio(store, cold, 9)
    _set_prio(store, hot, 1)
    _set_prio(store, mid, 5)
    order = [r["ref_id"] for r in store.stub_backlog()]
    assert order == [hot, mid, cold]


def test_stub_backlog_prio_ranked_sorts_ahead_of_unranked(store: Store) -> None:
    # Unranked (NULL) sorts after any explicit rank, even one made after
    # the unranked stub's creation — prio, not recency, drives the order.
    unranked = _stub(store, cite_key="prio_unranked2024", doi="10.1/prioun")
    ranked = _stub(store, cite_key="prio_ranked2024", doi="10.1/prioranked")
    _set_prio(store, ranked, 10)
    order = [r["ref_id"] for r in store.stub_backlog()]
    assert order == [ranked, unranked]


def test_stub_backlog_prio_outranks_chase_queue_tiebreak(store: Store) -> None:
    # sort='last-tried' (the chase-queue sort) still defers to prio first.
    tried_hot = _stub(store, cite_key="prio_tried_hot2024", doi="10.1/priotriedhot")
    never_cold = _stub(store, cite_key="prio_never_cold2024", doi="10.1/prionevercold")
    _fetch_event(store, tried_hot, "no_oa_version", hours_ago=1)
    _set_prio(store, tried_hot, 1)
    _set_prio(store, never_cold, 9)
    order = [r["ref_id"] for r in store.stub_backlog(sort="last-tried")]
    assert order == [tried_hot, never_cold]


# ── store engine: exhausted filter + pct ordering (gr763209) ─────────


def test_stub_backlog_exhausted_lists_failed_and_cooled_stubs(store: Store) -> None:
    # Fetch-exhausted = cooled no-OA bucket OR the latest pass's most
    # actionable outcome a real provider failure (the retrying-on-403
    # class). Never-tried, still-pending no-OA, deferral-class and
    # downloaded stubs all stay out.
    cooled = _stub(store, cite_key="ex_cooled1970", doi="10.1/excooled")
    _passes(store, cooled, "no_oa_version", [100, 50, 3])
    blocked = _stub(store, cite_key="ex_blocked2023", doi="10.1/exblocked")
    _fetch_event(
        store,
        blocked,
        "fetch_failed",
        hours_ago=1,
        source="fetcher:s2",
        payload=(
            '{"url": "https://www.mdpi.com/2227-9040/11/9/486/pdf", '
            "\"error\": \"Client error '403 Forbidden' for url 'x'\"}"
        ),
    )
    api_err = _stub(store, cite_key="ex_apierr2023", doi="10.1/exapierr")
    _fetch_event(store, api_err, "api_error", hours_ago=2, payload='{"status": 403}')
    # Transient / generic failures are not hand-fetch material.
    transient = _stub(store, cite_key="ex_5xx2023", doi="10.1/ex5xx")
    _fetch_event(store, transient, "api_error", hours_ago=2, payload='{"status": 503}')
    generic = _stub(store, cite_key="ex_generic2023", doi="10.1/exgeneric")
    _fetch_event(
        store,
        generic,
        "fetch_failed",
        hours_ago=2,
        payload='{"error": "connection reset"}',
    )
    never = _stub(store, cite_key="ex_never2024", doi="10.1/exnever")
    pending_oa = _stub(store, cite_key="ex_pending2020", doi="10.1/expending")
    _passes(store, pending_oa, "no_oa_version", [50, 3])  # 2 passes: not cooled
    deferred = _stub(store, cite_key="ex_deferred2024", doi="10.1/exdeferred")
    _fetch_event(store, deferred, "rate_limited", hours_ago=1)
    downloaded = _stub(store, cite_key="ex_got2024", doi="10.1/exgot")
    _fetch_event(store, downloaded, "fetch_ok", hours_ago=1)

    rows = store.stub_backlog(exhausted=True)
    assert {r["ref_id"] for r in rows} == {cooled, blocked, api_err}
    # The plain backlog still lists everything.
    assert len(store.stub_backlog()) == 9


def test_stub_backlog_orders_within_prio_step_by_rank_pct(store: Store) -> None:
    # Inside one prio step the stored score percentile beats request age;
    # stubs with no pct sort after the scored ones (date tiebreak there).
    cold_score = _stub(store, cite_key="pct_cold2024", doi="10.1/pctcold")
    hot_score = _stub(store, cite_key="pct_hot2024", doi="10.1/pcthot")
    unscored = _stub(store, cite_key="pct_none2024", doi="10.1/pctnone")
    hotter = _stub(store, cite_key="pct_prio1_2024", doi="10.1/pctprio1")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET prio = 5, meta = '{\"stub_rank_pct\": 0.2}'::jsonb "
            "WHERE ref_id = %s",
            (cold_score,),
        )
        conn.execute(
            "UPDATE refs SET prio = 5, meta = '{\"stub_rank_pct\": 0.9}'::jsonb "
            "WHERE ref_id = %s",
            (hot_score,),
        )
        conn.execute("UPDATE refs SET prio = 5 WHERE ref_id = %s", (unscored,))
        conn.execute("UPDATE refs SET prio = 1 WHERE ref_id = %s", (hotter,))
        conn.commit()

    # hot_score is the YOUNGER request but scores higher — it must lead.
    order = [r["ref_id"] for r in store.stub_backlog()]
    assert order == [hotter, hot_score, cold_score, unscored]


def test_chase_queue_order_ignores_rank_pct(store: Store) -> None:
    # sort='last-tried' keeps never-tried-first inside one prio step even
    # when a tried stub carries a higher stored score.
    tried = _stub(store, cite_key="cq_tried2024", doi="10.1/cqtried")
    never = _stub(store, cite_key="cq_never2024", doi="10.1/cqnever")
    _fetch_event(store, tried, "fetch_failed", hours_ago=30)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET prio = 5, meta = '{\"stub_rank_pct\": 0.9}'::jsonb "
            "WHERE ref_id = %s",
            (tried,),
        )
        conn.execute("UPDATE refs SET prio = 5 WHERE ref_id = %s", (never,))
        conn.commit()
    order = [
        r["ref_id"] for r in store.stub_backlog(id_kinds=("doi",), sort="last-tried")
    ]
    assert order == [never, tried]


def test_stub_backlog_row_carries_prio_by(store: Store) -> None:
    rid = _stub(store, cite_key="by_acq2024", doi="10.1/byacq")
    assert store.stub_backlog()[0]["prio_by"] == ""
    assert store.stub_backlog()[0]["rank_pct"] is None
    with store.pool.connection() as conn:
        conn.execute(
            'UPDATE refs SET prio = 1, meta = \'{"prio_by": "acquire"}\'::jsonb '
            "WHERE ref_id = %s",
            (rid,),
        )
        conn.commit()
    row = store.stub_backlog()[0]
    assert row["prio_by"] == "acquire"
    assert row["prio"] == 1


def test_stub_backlog_bad_rank_pct_meta_is_ignored(store: Store) -> None:
    # refs.meta is free-form — a non-numeric stub_rank_pct must not 500
    # the backlog query (regex-guarded cast).
    rid = _stub(store, cite_key="pct_bad2024", doi="10.1/pctbad")
    with store.pool.connection() as conn:
        conn.execute(
            'UPDATE refs SET meta = \'{"stub_rank_pct": "not-a-number"}\'::jsonb '
            "WHERE ref_id = %s",
            (rid,),
        )
        conn.commit()
    row = store.stub_backlog()[0]
    assert row["rank_pct"] is None


# ── store engine: datasheet stubs (gr520099) ─────────────────────────


def test_stub_backlog_kind_datasheet_lists_bodiless(store: Store) -> None:
    rid = _ds_stub(store, cite_key="kxob25", part_lcsc="C5358484", title="KXOB25-05X3F")
    rows = store.stub_backlog(kind="datasheet")
    assert [r["ref_id"] for r in rows] == [rid]
    assert rows[0]["title"] == "KXOB25-05X3F"
    assert rows[0]["part_lcsc"] == "C5358484"
    assert rows[0]["cite_key"] == "kxob25"


def test_stub_backlog_kind_datasheet_needs_no_external_id(store: Store) -> None:
    # The paper predicate's fetchable-id leg (doi/arxiv/s2) must NOT
    # apply — a datasheet stub's only fill is a manual named drop.
    rid = _ds_stub(store, cite_key="nodoids", title="no ids")
    assert [r["ref_id"] for r in store.stub_backlog(kind="datasheet")] == [rid]


def test_stub_backlog_kind_datasheet_excludes_filled_and_papers(store: Store) -> None:
    filled = _ds_stub(store, cite_key="filledds")
    _mark_held(store, filled)
    paper_stub = _stub(store, cite_key="ppstub2024", doi="10.1/x")
    want = _ds_stub(store, cite_key="wantds")
    assert [r["ref_id"] for r in store.stub_backlog(kind="datasheet")] == [want]
    # …and the datasheet stub doesn't leak into the paper backlog.
    assert [r["ref_id"] for r in store.stub_backlog()] == [paper_stub]
    assert store.stub_backlog_count(kind="datasheet") == 1


def test_stub_predicate_rejects_a_bad_kind(store: Store) -> None:
    # kind is spliced into SQL — anything but a lowercase slug is refused.
    with pytest.raises(ValueError, match="invalid kind"):
        store.stub_backlog(kind="paper' OR '1'='1")


# ── dispatch: search(kind='datasheet', view='stubs') (gr520099) ──────


def test_view_stubs_datasheet_empty_message(
    runtime_with_store: PrecisRuntime,
) -> None:
    out = runtime_with_store.dispatch("search", {"kind": "datasheet", "view": "stubs"})
    assert "no datasheet stubs" in out


def test_view_stubs_datasheet_lists_backlog(runtime_with_store: PrecisRuntime) -> None:
    store = runtime_with_store.hub.store
    assert store is not None
    rid = _ds_stub(store, cite_key="kxob121", part_lcsc="C5156220", title="KXOB121K04F")
    handle = handle_registry.format_handle("datasheet", rid)

    out = runtime_with_store.dispatch("search", {"kind": "datasheet", "view": "stubs"})
    assert "datasheets still needing a PDF" in out
    assert handle in out
    assert "C5156220" in out
    assert "[kxob121]" in out
    assert "KXOB121K04F" in out
    assert "awaiting fill" in out
    assert f"<inbox>/datasheets/{handle}.pdf" in out


def test_view_stubs_datasheet_q_filters_backlog(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr608580: ``q=`` filters datasheet stubs by metadata match — the
    title, the cite_key and the part number all feed the match."""
    store = runtime_with_store.hub.store
    assert store is not None
    keep = _ds_stub(store, cite_key="dsq2024", title="KXOB25 regulator")
    drop = _ds_stub(store, cite_key="dsq2025", title="unrelated part")
    keep_part = _ds_stub(
        store, cite_key="dsq2026", part_lcsc="C5358484", title="buck module"
    )

    out = runtime_with_store.dispatch(
        "search", {"kind": "datasheet", "view": "stubs", "q": "regulator"}
    )
    assert handle_registry.format_handle("datasheet", keep) in out
    assert handle_registry.format_handle("datasheet", drop) not in out

    out = runtime_with_store.dispatch(
        "search", {"kind": "datasheet", "view": "stubs", "q": "C5358484"}
    )
    assert handle_registry.format_handle("datasheet", keep_part) in out
    assert handle_registry.format_handle("datasheet", keep) not in out


def test_view_stubs_unknown_kind_refused(runtime_with_store: PrecisRuntime) -> None:
    out = runtime_with_store.dispatch("search", {"kind": "gripe", "view": "stubs"})
    assert "gripe" in out
    assert "paper" in out and "datasheet" in out


def test_view_stubs_datasheet_trailer_hints_round_trip(
    runtime_with_store: PrecisRuntime,
) -> None:
    """The ``da`` trailer's advertised calls must parse and execute."""
    store = runtime_with_store.hub.store
    assert store is not None
    _ds_stub(store, cite_key="dsh2024", part_lcsc="C25900", title="sheet")
    out = runtime_with_store.dispatch("search", {"kind": "datasheet", "view": "stubs"})
    assert_hints_round_trip(out, runtime_with_store.dispatch)


# ── store engine: llm_label / llm_reason (stub_rank Tier-2 band) ─────


def test_stub_backlog_row_llm_label_defaults_empty(store: Store) -> None:
    _stub(store, cite_key="unlabeled2024", doi="10.1/unlabeled")
    row = store.stub_backlog()[0]
    assert row["llm_label"] == ""
    assert row["llm_reason"] == ""


def test_stub_backlog_row_carries_llm_label_and_reason(store: Store) -> None:
    rid = _stub(store, cite_key="labeled2024", doi="10.1/labeled")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET meta = meta || %s::jsonb WHERE ref_id = %s",
            ('{"llm_label": "core", "llm_reason": "fits the quest"}', rid),
        )
    row = store.stub_backlog()[0]
    assert row["llm_label"] == "core"
    assert row["llm_reason"] == "fits the quest"


# ── dispatch: search(view='stubs') ──────────────────────────────────


def test_view_stubs_empty_message(runtime_with_store: PrecisRuntime) -> None:
    out = runtime_with_store.dispatch("search", {"view": "stubs"})
    assert "no stub papers" in out


def test_view_stubs_lists_backlog(runtime_with_store: PrecisRuntime) -> None:
    store = runtime_with_store.hub.store
    assert store is not None
    rid = _stub(store, cite_key="needit2024", doi="10.1/needit")

    out = runtime_with_store.dispatch("search", {"view": "stubs"})
    assert "papers we still need to get" in out
    # Rows print the universal ``pa<id>`` handle, not a bare
    # ``ref {id}`` (which only resolves via the fallback that fires
    # the bare_numeric_hint WARNING).
    assert _pa(rid) in out
    assert "10.1/needit" in out
    assert "DREAM:acquire" in out  # the Next: block points at the tag view
    # The stub-mint hint uses the same handle, quoted as a get() id=.
    assert f"{render_verb('get', 'paper', id=str(_pa(rid)))}" in out
    # And the tag-sweep hint uses the single-kind form (gr311340: paper
    # search now has its own recency-ordered tags-only path, so the
    # cross-kind wildcard is no longer needed here).
    assert 'search {"t": "paper", "tags": ["DREAM:acquire"]}' in out


def test_view_stubs_shows_prio_when_ranked(runtime_with_store: PrecisRuntime) -> None:
    store = runtime_with_store.hub.store
    assert store is not None
    rid = _stub(store, cite_key="ranked2024x", doi="10.1/rankedx")
    _set_prio(store, rid, 2)

    out = runtime_with_store.dispatch("search", {"view": "stubs"})
    assert "prio 2" in out


def test_view_stubs_names_an_on_ladder_prio(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr592664 — the stub backlog spells the same axis the write took:
    an on-ladder prio renders its ladder name (``prio 3 (high)``); the
    off-ladder numbers the neighbouring tests rank stay bare."""
    store = runtime_with_store.hub.store
    assert store is not None
    rid = _stub(store, cite_key="named2024x", doi="10.1/namedx")
    _set_prio(store, rid, 3)

    out = runtime_with_store.dispatch("search", {"view": "stubs"})
    assert "prio 3 (high)" in out


def test_view_stubs_omits_prio_when_unranked(runtime_with_store: PrecisRuntime) -> None:
    store = runtime_with_store.hub.store
    assert store is not None
    _stub(store, cite_key="unranked2024x", doi="10.1/unrankedx")

    out = runtime_with_store.dispatch("search", {"view": "stubs"})
    assert "prio" not in out


def test_view_stubs_shows_llm_label_and_reason_line(
    runtime_with_store: PrecisRuntime,
) -> None:
    store = runtime_with_store.hub.store
    assert store is not None
    rid = _stub(store, cite_key="labeled2024x", doi="10.1/labeledx")
    _set_prio(store, rid, 2)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET meta = meta || %s::jsonb WHERE ref_id = %s",
            ('{"llm_label": "core", "llm_reason": "fits the quest"}', rid),
        )

    out = runtime_with_store.dispatch("search", {"view": "stubs"})
    assert "prio 2  · core" in out
    assert "fits the quest" in out


def test_view_stubs_omits_reason_line_without_a_label(
    runtime_with_store: PrecisRuntime,
) -> None:
    store = runtime_with_store.hub.store
    assert store is not None
    _stub(store, cite_key="nolabel2024x", doi="10.1/nolabelx")

    out = runtime_with_store.dispatch("search", {"view": "stubs"})
    assert "·" not in out


def test_view_stubs_q_filters_backlog(runtime_with_store: PrecisRuntime) -> None:
    """gr608580: ``q=`` narrows the stub backlog by metadata match — a
    stub has no body chunks to rank, so the match is the title tsquery
    plus a literal cite_key/identifier substring."""
    store = runtime_with_store.hub.store
    assert store is not None
    nitrate = _stub(store, cite_key="nitrate2024", doi="10.1/nitrate")
    other = _stub(store, cite_key="other2024", doi="10.1/other")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET title = 'Nitrate reduction on copper' WHERE ref_id = %s",
            (nitrate,),
        )
        conn.execute(
            "UPDATE refs SET title = 'Perovskite solar cells' WHERE ref_id = %s",
            (other,),
        )

    out = runtime_with_store.dispatch(
        "search", {"view": "stubs", "q": "nitrate reduction"}
    )
    assert _pa(nitrate) in out
    assert _pa(other) not in out

    # A q that is an identifier/cite_key substring still hits.
    out = runtime_with_store.dispatch("search", {"view": "stubs", "q": "10.1/other"})
    assert _pa(other) in out
    assert _pa(nitrate) not in out

    out = runtime_with_store.dispatch("search", {"view": "stubs", "q": "nitrate2024"})
    assert _pa(nitrate) in out


def test_view_stubs_q_filter_empty_is_not_the_backlog(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr608580: a filtered miss must not read as "0 stubs" — the empty
    message names the filters instead of claiming nothing is wanted."""
    store = runtime_with_store.hub.store
    assert store is not None
    _stub(store, cite_key="stillwanted2024", doi="10.1/stillwanted")

    out = runtime_with_store.dispatch(
        "search", {"view": "stubs", "q": "zz-no-such-topic-zz"}
    )
    assert "no stub papers match those filters" in out
    assert "no stub papers —" not in out


def test_view_stubs_since_until_filter(runtime_with_store: PrecisRuntime) -> None:
    """gr608580: ``since=``/``until=`` bound ``refs.created_at``."""
    store = runtime_with_store.hub.store
    assert store is not None
    old = _stub(store, cite_key="old2020", doi="10.1/old")
    new = _stub(store, cite_key="new2024", doi="10.1/new")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = '2020-06-01'::timestamptz WHERE ref_id = %s",
            (old,),
        )

    out = runtime_with_store.dispatch(
        "search", {"view": "stubs", "since": "2020-01-01"}
    )
    assert _pa(old) in out and _pa(new) in out

    out = runtime_with_store.dispatch(
        "search", {"view": "stubs", "since": "2099-01-01"}
    )
    assert "no stub papers match those filters" in out

    out = runtime_with_store.dispatch(
        "search", {"view": "stubs", "until": "2021-01-01"}
    )
    assert _pa(old) in out
    assert _pa(new) not in out

    out = runtime_with_store.dispatch(
        "search", {"view": "stubs", "since": "not-a-date"}
    )
    assert "[error:BadInput]" in out
    assert "since=" in out


def test_view_stubs_include_exclude_ref_ids(runtime_with_store: PrecisRuntime) -> None:
    """gr608580: the ref-id channel the cite facets resolve into also
    works as direct args."""
    store = runtime_with_store.hub.store
    assert store is not None
    keep = _stub(store, cite_key="keep2024", doi="10.1/keep")
    drop = _stub(store, cite_key="drop2024", doi="10.1/drop")

    out = runtime_with_store.dispatch(
        "search", {"view": "stubs", "exclude_ref_ids": [drop]}
    )
    assert _pa(keep) in out
    assert _pa(drop) not in out

    out = runtime_with_store.dispatch(
        "search", {"view": "stubs", "include_ref_ids": [drop]}
    )
    assert _pa(drop) in out
    assert _pa(keep) not in out

    # An empty include set means "restricted to nothing", not unfiltered.
    out = runtime_with_store.dispatch(
        "search", {"view": "stubs", "include_ref_ids": []}
    )
    assert "no stub papers match those filters" in out


# ── dispatch: exhausted filter + prio setter attribution (gr763209) ────


def test_view_stubs_exhausted_filter(
    runtime_with_store: PrecisRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr763209: ``args={'exhausted': True}`` lists only the fetch-exhausted
    stubs — provider-failure retries and the cooled no-OA bucket — for
    hand-fetching."""
    from precis.tools import core

    monkeypatch.setattr(core, "_get_runtime", lambda: runtime_with_store)
    store = runtime_with_store.hub.store
    assert store is not None
    cooled = _stub(store, cite_key="vx_cooled1970", doi="10.1/vxcooled")
    _passes(store, cooled, "no_oa_version", [100, 50, 3])
    blocked = _stub(store, cite_key="vx_blocked2023", doi="10.1/vxblocked")
    _fetch_event(
        store,
        blocked,
        "fetch_failed",
        hours_ago=1,
        payload="{\"error\": \"Client error '403 Forbidden' for url 'x'\"}",
    )
    never = _stub(store, cite_key="vx_never2024", doi="10.1/vxnever")

    out = core.search(kind="paper", view="stubs", args={"exhausted": True})
    assert isinstance(out, str)
    assert "state=fetch-exhausted" in out
    assert _pa(cooled) in out
    assert _pa(blocked) in out
    assert _pa(never) not in out

    # An exhausted slice that filters to nothing names the filters.
    out = core.search(
        kind="paper", view="stubs", args={"exhausted": True}, q="zz-no-such-topic-zz"
    )
    assert isinstance(out, str)
    assert "no stub papers match those filters" in out

    out = core.search(kind="paper", view="stubs", args={"exhausted": False})
    assert isinstance(out, str)
    assert _pa(never) in out
    assert "state=fetch-exhausted" not in out


def test_view_stubs_exhausted_datasheet_refused(
    runtime_with_store: PrecisRuntime,
) -> None:
    """The exhausted filter is paper-only: datasheet stubs have no fetch
    state for it to select on."""
    store = runtime_with_store.hub.store
    assert store is not None
    _ds_stub(store, cite_key="vx_ds2024", title="VXDS")
    out = runtime_with_store.dispatch(
        "search", {"kind": "datasheet", "view": "stubs", "exhausted": True}
    )
    assert "[error:BadInput]" in out
    assert "paper-only" in out


def test_view_stubs_names_a_prio_the_ranker_did_not_set(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr763209: a pinned prio says who set it, so an ``off``-labeled stub
    at prio 1 reads as pinned by an explicit request, not mis-ranked."""
    store = runtime_with_store.hub.store
    assert store is not None
    rid = _stub(store, cite_key="vx_acq2024", doi="10.1/vxacq")
    _set_prio(store, rid, 1)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET meta = meta || %s::jsonb WHERE ref_id = %s",
            (
                '{"prio_by": "acquire", "llm_label": "off", '
                '"llm_reason": "Irrelevant to Pd catalysis"}',
                rid,
            ),
        )
        conn.commit()

    out = runtime_with_store.dispatch("search", {"view": "stubs"})
    assert "prio 1 (urgent)  · set by acquire  · off" in out
    assert "Irrelevant to Pd catalysis" in out


# ── dispatch: search(view='chase-queue') ─────────────────────────────


def test_view_chase_queue_empty_message(runtime_with_store: PrecisRuntime) -> None:
    out = runtime_with_store.dispatch("search", {"view": "chase-queue"})
    assert "no DOI-only stubs" in out


def test_view_chase_queue_is_doi_only(runtime_with_store: PrecisRuntime) -> None:
    store = runtime_with_store.hub.store
    assert store is not None
    doi_rid = _stub(store, cite_key="cq_doi2024", doi="10.1/cqdoi")
    arxiv_rid = _stub(store, cite_key="cq_arxiv2024", arxiv="2401.00004")

    out = runtime_with_store.dispatch("search", {"view": "chase-queue"})
    assert "chase queue" in out
    assert _pa(doi_rid) in out
    assert _pa(arxiv_rid) not in out


def test_view_chase_queue_never_tried_first(runtime_with_store: PrecisRuntime) -> None:
    store = runtime_with_store.hub.store
    assert store is not None
    tried = _stub(store, cite_key="cq_tried2024", doi="10.1/cqtried")
    _fetch_event(store, tried, "no_oa_version", hours_ago=1)
    never = _stub(store, cite_key="cq_never2024", doi="10.1/cqnever")

    out = runtime_with_store.dispatch("search", {"view": "chase-queue"})
    assert out.index(_pa(never)) < out.index(_pa(tried))


def test_view_chase_queue_ignores_q(runtime_with_store: PrecisRuntime) -> None:
    store = runtime_with_store.hub.store
    assert store is not None
    rid = _stub(store, cite_key="cq_qignored2024", doi="10.1/cqqignored")

    out = runtime_with_store.dispatch(
        "search", {"view": "chase-queue", "q": "totally unrelated query"}
    )
    assert _pa(rid) in out


def test_view_chase_queue_shows_prio_when_ranked(
    runtime_with_store: PrecisRuntime,
) -> None:
    store = runtime_with_store.hub.store
    assert store is not None
    rid = _stub(store, cite_key="cq_ranked2024", doi="10.1/cqranked")
    _set_prio(store, rid, 7)

    out = runtime_with_store.dispatch("search", {"view": "chase-queue"})
    assert "prio 7" in out


def test_view_stubs_trailer_hints_round_trip(runtime_with_store: PrecisRuntime) -> None:
    """Every ``get``/``search`` the ``view='stubs'`` trailer advertises
    must parse and execute. Covers the tags-only sweep needing the
    cross-kind branch, and the bare-numeric ``id=`` row/hint replaced
    with the ``pa<id>`` handle."""
    store = runtime_with_store.hub.store
    assert store is not None
    _stub(store, cite_key="rt2024", doi="10.1/rt")
    out = runtime_with_store.dispatch("search", {"view": "stubs"})
    assert_hints_round_trip(out, runtime_with_store.dispatch)


def test_view_chase_queue_trailer_hints_round_trip(
    runtime_with_store: PrecisRuntime,
) -> None:
    """Same round-trip guard for ``view='chase-queue'``."""
    store = runtime_with_store.hub.store
    assert store is not None
    _stub(store, cite_key="cqrt2024", doi="10.1/cqrt")
    out = runtime_with_store.dispatch("search", {"view": "chase-queue"})
    assert_hints_round_trip(out, runtime_with_store.dispatch)


# ── store engine: requeue_stubs_for_fetch (Part 3) ───────────────────


def _has_oa_requeued(store: Store, ref_id: int) -> bool:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta ? 'oa_requeued' FROM refs WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    return bool(row and row[0])


def test_requeue_stubs_for_fetch_stamps_never_tried_doi_stubs(store: Store) -> None:
    a = _stub(store, cite_key="rq_a2024", doi="10.1/rqa")
    b = _stub(store, cite_key="rq_b2024", doi="10.1/rqb")
    # An arxiv-only stub is out of scope (requeue is DOI-only).
    _stub(store, cite_key="rq_c2024", arxiv="2401.00005")

    stamped = store.requeue_stubs_for_fetch(limit=25)
    assert stamped == 2
    assert _has_oa_requeued(store, a)
    assert _has_oa_requeued(store, b)

    events = store.events_for(a)
    assert any(e.event == "oa_requeued" for e in events)


def test_requeue_stubs_for_fetch_caps_at_limit(store: Store) -> None:
    for i in range(5):
        _stub(store, cite_key=f"rq_lim{i}2024", doi=f"10.1/rqlim{i}")
    stamped = store.requeue_stubs_for_fetch(limit=2)
    assert stamped == 2


def test_requeue_stubs_for_fetch_skips_already_stamped(store: Store) -> None:
    a = _stub(store, cite_key="rq_skip2024", doi="10.1/rqskip")
    first = store.requeue_stubs_for_fetch(limit=25)
    assert first == 1
    assert _has_oa_requeued(store, a)

    # A second call must not re-stamp / double-count the already-stamped stub.
    second = store.requeue_stubs_for_fetch(limit=25)
    assert second == 0


def test_requeue_stubs_for_fetch_excludes_already_tried(store: Store) -> None:
    tried = _stub(store, cite_key="rq_tried2024", doi="10.1/rqtried")
    _fetch_event(store, tried, "no_oa_version", hours_ago=1)
    stamped = store.requeue_stubs_for_fetch(limit=25)
    assert stamped == 0
    assert not _has_oa_requeued(store, tried)


def test_requeue_stubs_for_fetch_ref_ids_scopes_to_one_stub(store: Store) -> None:
    """``ref_ids=`` (the Sources/Cited tabs' single-paper Fetch) stamps
    only the named stub even when other eligible stubs exist."""
    a = _stub(store, cite_key="rq_scope_a2024", doi="10.1/rqscopea")
    b = _stub(store, cite_key="rq_scope_b2024", doi="10.1/rqscopeb")
    stamped = store.requeue_stubs_for_fetch(ref_ids=[a])
    assert stamped == 1
    assert _has_oa_requeued(store, a)
    assert not _has_oa_requeued(store, b)


def test_requeue_stubs_for_fetch_id_kinds_widens_to_s2_only_stub(store: Store) -> None:
    """The single-ref caller widens ``id_kinds`` past the batch button's
    DOI-only default so an S2-only stub (no DOI resolved yet) still gets
    stamped."""
    ref = store.insert_ref(kind="paper", slug="rq_s2only2024", title="X", meta={})
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO ref_identifiers (ref_id, id_kind, id_value, source) "
            "VALUES (%s, 's2', 'abc123', 'manual')",
            (ref.id,),
        )
    # DOI-only default (the batch caller's behaviour) skips it...
    assert store.requeue_stubs_for_fetch(ref_ids=[ref.id]) == 0
    # ...but widening id_kinds picks it up.
    stamped = store.requeue_stubs_for_fetch(
        ref_ids=[ref.id], id_kinds=("doi", "arxiv", "s2")
    )
    assert stamped == 1
    assert _has_oa_requeued(store, ref.id)
