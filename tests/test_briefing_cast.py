"""Tests for the morning reading-brief producer (lanes degrade to empty)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from precis.reading.briefing_cast import (
    _DORMANT_NUDGE_KEY,
    _LOOKBACK_HOURS,
    _cite_token,
    _doctor_report_line,
    _dormant_nudge,
    _filter_finding_cites,
    _lane_quest,
    _lane_reading,
    _lane_recall,
    _lane_system_activity,
    _render_papers,
    build_reading_briefing,
)
from precis.workers.doctor_report import DoctorReport


def test_finding_cite_filter_preserves_other_lanes_and_paragraph_boundaries() -> None:
    lanes = {"system_activity": "Finding [fi1]", "quest": "Latest deed [fi2]"}
    assert (
        _filter_finding_cites("Finding [fi1].\n\nQuest [fi2]. Ghost [fi3].", lanes)
        == "Finding [fi1].\n\nQuest [fi2]. Ghost."
    )
    assert _filter_finding_cites(" [fi3]\n\n[fi4] ", lanes) == ""


class _FakeClient:
    def __init__(self, text: str) -> None:
        self._text = text
        self.calls: list[Any] = []

    def complete(self, messages: list[dict[str, str]]) -> Any:
        self.calls.append(messages)
        return SimpleNamespace(text=self._text, total_tokens=5)


class _NudgeStore:
    """A minimal store exercising only the quest lane's reads/writes: a
    ``list_refs`` over quest status tags + the ``app_state`` get/set pair.
    No DB — the decaying-nudge logic is pure over these four calls."""

    def __init__(self, active: list[Any], dormant: list[Any]) -> None:
        self._active = active
        self._dormant = dormant
        self.kv: dict[str, str] = {}

    def list_refs(self, *, kind: str, tags: list[str], limit: int) -> list[Any]:
        return self._active if tags == ["STATUS:active"] else self._dormant

    def get_setting(self, key: str) -> str | None:
        return self.kv.get(key)

    def set_setting(self, key: str, value: str) -> None:
        self.kv[key] = value


class TestLanesDegrade:
    def test_unbuilt_lanes_are_empty(self, store: Any) -> None:
        assert _lane_reading(store, now=datetime.now(UTC)) == ""  # no papers opened
        assert _lane_quest(store, now=datetime.now(UTC)) == ""  # no quests


class TestDormantNudgeDecay:
    def test_nudge_fires_on_a_doubling_cadence_then_resets_when_active(self) -> None:
        dormant = [SimpleNamespace(id=1, title="Strive for X")]
        st = _NudgeStore(active=[], dormant=dormant)
        base = datetime(2026, 7, 17, tzinfo=UTC)

        fired = [
            d
            for d in range(20)
            if _lane_quest(st, now=base + timedelta(days=d)).startswith("DORMANT")
        ]
        # Days 0,1,3,7,15 — the quiet window doubles (1 → 2 → 4 → 8) each fire.
        assert fired == [0, 1, 3, 7, 15]

        # An active quest re-engages the human → the decay cursor resets so a
        # future dormancy nudges from scratch again.
        st._active = [SimpleNamespace(id=9, title="Strive live")]
        _lane_quest(st, now=base + timedelta(days=16))
        assert st.get_setting(_DORMANT_NUDGE_KEY) == '{"last": null, "fires": 0}'

        st._active = []
        # First morning after the reset fires immediately (fresh decay).
        assert _lane_quest(st, now=base + timedelta(days=17)).startswith("DORMANT")

    def test_no_quests_at_all_is_silent(self) -> None:
        st = _NudgeStore(active=[], dormant=[])
        assert _lane_quest(st, now=datetime.now(UTC)) == ""
        assert st.kv == {}  # nothing dormant → no cursor written

    def test_dormant_nudge_links_the_named_strivings(self) -> None:
        # A firing morning collects the nudged quests as ``related-to`` sources
        # so the report links back to "the palladium catalyst" et al. — the same
        # graph edge the active-quest branch writes (bug: it never did before).
        dormant = [
            SimpleNamespace(id=164903, title="Pd catalyst for NO to ammonia"),
            SimpleNamespace(id=200, title="Second striving"),
        ]
        st = _NudgeStore(active=[], dormant=dormant)
        src: list[Any] = []
        text = _dormant_nudge(
            st, dormant, now=datetime(2026, 7, 21, tzinfo=UTC), sources=src
        )
        assert text.startswith("DORMANT")
        assert (164903, "related-to") in src
        assert (200, "related-to") in src

    def test_dormant_nudge_quiet_morning_links_nothing(self) -> None:
        # A quiet (off-cadence) morning returns "" and must write no source.
        dormant = [SimpleNamespace(id=1, title="Strive")]
        st = _NudgeStore(active=[], dormant=dormant)
        base = datetime(2026, 7, 21, tzinfo=UTC)
        _dormant_nudge(st, dormant, now=base, sources=[])  # first fire → 1-day window
        src: list[Any] = []
        # A same-day re-check is inside that quiet window → silent, links nothing.
        assert _dormant_nudge(st, dormant, now=base, sources=src) == ""
        assert src == []


class TestPaperLane:
    def test_render_papers_carries_cite_markers_and_true_total(self) -> None:
        # Ten named papers but a true overnight total of 23: the header must
        # report the real count (the "12 papers" under-count bug) and note the
        # un-named remainder; each deep paper carries its [[pa<id>]] marker.
        papers = [
            SimpleNamespace(
                id=1000 + i,
                title=f"Paper {i}",
                meta={"abstract": f"Abstract {i}."},
            )
            for i in range(10)
        ]
        out = _render_papers(papers, total=23)
        assert out.startswith("Papers acquired or updated by background jobs (23)")
        assert "13 more not listed here" in out  # 23 total − 10 named
        # The top papers carry a copy-me citation marker for the model.
        assert _cite_token(papers[0]) == "[[pa1000]]"
        assert "[[pa1000]]" in out

    def test_render_papers_falls_back_to_named_count(self) -> None:
        papers = [SimpleNamespace(id=5, title="Solo", meta={})]
        out = _render_papers(papers)  # no total → the named count
        assert out.startswith("Papers acquired or updated by background jobs (1)")
        assert "more not listed" not in out

    def test_render_papers_splits_new_from_background_updates(self) -> None:
        # gr434185: the total counts any ref.updated_at bump (workers
        # re-processing old papers), so the header must not read as human
        # reads or all-new acquisitions.
        papers = [SimpleNamespace(id=7, title="Old", meta={})]
        out = _render_papers(papers, total=10000, new=12)
        assert out.startswith("Papers newly acquired (12); 9988 older papers")
        assert "background jobs (automated, not reads by you)" in out


class TestPaperClusterLinks:
    """gr415941: each paper's cluster rides a ``[label](/clusters?…)`` display
    link beside its ``[[pa<id>]]`` cite marker — linked on the page, silent
    but for its anchor text in the audio."""

    def test_depth_paper_carries_cluster_display_link(self) -> None:
        papers = [SimpleNamespace(id=42, title="Azo paper", meta={})]
        out = _render_papers(
            papers,
            clusters={42: "[azobenzene photoswitch](/clusters?scope=paper&path=4.7)"},
        )
        assert "[[pa42]]" in out
        assert (
            "cluster: [azobenzene photoswitch](/clusters?scope=paper&path=4.7)" in out
        )

    def test_paper_without_a_cluster_renders_as_before(self) -> None:
        papers = [SimpleNamespace(id=1, title="Solo", meta={})]
        out = _render_papers(papers, clusters={})
        assert "cluster:" not in out

    def test_tail_papers_carry_cluster_links_too(self) -> None:
        papers = [SimpleNamespace(id=i, title=f"Paper {i}", meta={}) for i in range(8)]
        out = _render_papers(
            papers, clusters={7: "[gnr bandgap](/clusters?scope=paper&path=9.2)"}
        )
        assert "Paper 7 [[pa7]] [gnr bandgap](/clusters?scope=paper&path=9.2)" in out

    def test_lookup_picks_the_plurality_leaf_and_labels_it(self, store: Any) -> None:
        import json

        from precis.reading.briefing_cast import _paper_cluster_links

        paper = store.insert_ref(
            kind="paper", slug=f"paper-{uuid.uuid4().hex[:8]}", title="P"
        )
        chunks = store.drafts.add_chunks(
            ref_id=paper.id,
            chunk_kind="paragraph",
            text="one\n\ntwo\n\nthree",
            split=True,
            kind="paper",
        )
        with store.pool.connection() as conn:
            run_id = conn.execute(
                "INSERT INTO cluster_runs (scope, status, finished_at) "
                "VALUES ('paper', 'ok', now()) RETURNING run_id"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO cluster_cells "
                "(run_id, path, depth, grid_row, grid_col, words) "
                "VALUES (%s, '4.7', 1, 0, 0, %s), (%s, '2.1', 1, 0, 1, %s)",
                (
                    run_id,
                    json.dumps(
                        [
                            {"w": "azobenzene", "s": 1.0},
                            {"w": "photoswitch", "s": 0.5},
                            {"w": "dendrimer", "s": 0.2},
                        ]
                    ),
                    run_id,
                    json.dumps([{"w": "graphene", "s": 1.0}]),
                ),
            )
            # Two of three chunks on leaf 4.7 — the plurality wins the link.
            for i, ch in enumerate(chunks):
                conn.execute(
                    "INSERT INTO cluster_assignments "
                    "(run_id, chunk_id, ref_id, leaf_path) "
                    "VALUES (%s, %s, %s, %s)",
                    (run_id, ch.chunk_id, paper.id, "4.7" if i < 2 else "2.1"),
                )

        links = _paper_cluster_links(store, [int(paper.id)])
        assert links == {
            int(paper.id): ("[azobenzene photoswitch](/clusters?scope=paper&path=4.7)")
        }

    def test_lookup_degrades_when_ref_is_unclustered(self, store: Any) -> None:
        from precis.reading.briefing_cast import _paper_cluster_links

        # No assignments for these refs anywhere → {} (or nothing for them).
        links = _paper_cluster_links(store, [-1, -2])
        assert links.get(-1) is None and links.get(-2) is None


class TestReadingLane:
    """``chunks.last_seen`` past the ingest default is the "human opened this
    paper" signal; a paper whose chunks were never opened (``last_seen`` still
    at its ingest default) must not surface."""

    def _seed_paper(self, store: Any, *, title: str) -> Any:
        paper = store.insert_ref(
            kind="paper",
            slug=f"paper-{uuid.uuid4().hex[:8]}",
            title=title,
            meta={"abstract": "An abstract."},
        )
        store.drafts.add_chunks(
            ref_id=paper.id,
            chunk_kind="paragraph",
            text="Body text.",
            split=True,
            kind="paper",
        )
        return paper

    def test_recently_opened_paper_surfaces_with_a_related_to_source(
        self, store: Any
    ) -> None:
        opened = self._seed_paper(store, title="Opened paper — Pd catalyst")
        # Simulate a human open: last_seen jumps well past created_at (the
        # ingest default), the way store.bump_salience_for_ref stamps it.
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE chunks SET last_seen = now() + interval '2 hours' "
                "WHERE ref_id = %s",
                (opened.id,),
            )

        src: list[Any] = []
        out = _lane_reading(store, now=datetime.now(UTC), sources=src)

        assert "Opened paper — Pd catalyst" in out
        assert out.startswith("READING")
        assert (int(opened.id), "related-to") in src

    def test_never_opened_paper_is_excluded(self, store: Any) -> None:
        # last_seen defaults to created_at (== ingest time) — never opened.
        self._seed_paper(store, title="Never-opened paper")

        out = _lane_reading(store, now=datetime.now(UTC), sources=[])

        assert "Never-opened paper" not in out
        assert out == ""

    def test_reading_lane_wired_through_gather_lanes(self, store: Any) -> None:
        from precis.reading.briefing_cast import _gather_lanes

        opened = self._seed_paper(store, title="Wired-in paper")
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE chunks SET last_seen = now() + interval '2 hours' "
                "WHERE ref_id = %s",
                (opened.id,),
            )
        now = datetime.now(UTC)
        lanes, sources = _gather_lanes(
            store,
            date_tag="2999-01-01",
            cutoff=now - timedelta(hours=_LOOKBACK_HOURS),
            now=now,
        )
        assert "Wired-in paper" in lanes["reading"]
        assert (int(opened.id), "related-to") in sources


class TestRecallLane:
    """The leech lane is scoped to the ``Precis`` deck + its ``Precis::<topic>``
    sub-decks; cards the human parked in other decks (retired / re-activate
    piles) must not surface, however bad their recall stats."""

    def _seed_leech(self, store: Any, *, title: str, deck: str) -> Any:
        return store.insert_ref(
            kind="anki",
            slug=None,
            title=title,
            meta={
                "deck": deck,
                "fields": {"Text": f"body of {title}"},
                "anki_stats": {"lapses_total": 9, "ease_min": 1.3},
            },
        )

    def test_precis_deck_leech_surfaces_but_foreign_deck_does_not(
        self, store: Any
    ) -> None:
        tag = uuid.uuid4().hex[:8]
        self._seed_leech(store, title=f"precis-top-{tag}", deck="Precis")
        self._seed_leech(store, title=f"precis-sub-{tag}", deck="Precis::chinese")
        self._seed_leech(store, title=f"retired-{tag}", deck="z(Re-activate)")

        out = _lane_recall(store, cutoff=datetime.now(UTC))

        assert f"precis-top-{tag}" in out
        assert f"precis-sub-{tag}" in out
        assert f"retired-{tag}" not in out


class TestBuild:
    def test_no_material_returns_none_without_calling_model(self, store: Any) -> None:
        client = _FakeClient("unused")
        # A far-future date: no news, and the overnight window catches nothing new
        # attributable to this run. If the shared DB happens to have activity, the
        # lane may be non-empty — so assert the weaker invariant on a clean date
        # only when nothing composed.
        out = build_reading_briefing(
            store, client=client, date_tag=f"2999-01-{uuid.uuid4().hex[:2]}"
        )
        if out is None:
            assert client.calls == []  # never consulted the model with no material

    def test_paper_lane_flows_into_a_composed_draft(self, store: Any) -> None:
        # News is Workstream B's split: it no longer feeds the compose lanes
        # (it's prepended at narration instead) — a paper is now the material
        # that drives a compose.
        date_tag = f"2026-07-{uuid.uuid4().hex[:2]}"
        paper = store.insert_ref(
            kind="paper",
            slug=f"paper-{uuid.uuid4().hex[:8]}",
            title="Single-atom Pd catalyses ammonia synthesis at 1 bar",
            meta={"abstract": "We report a single-atom palladium catalyst."},
        )
        client = _FakeClient("Good morning.\n\nHere is your day.\n\nGo gently.")

        draft_id = build_reading_briefing(store, client=client, date_tag=date_tag)

        assert draft_id is not None
        assert client.calls  # the paper lane gave it material → model consulted
        # The composed brief is a cast draft with paragraphs + the voice profile.
        with store.pool.connection() as conn:
            meta = conn.execute(
                "SELECT meta FROM refs WHERE ref_id=%s", (draft_id,)
            ).fetchone()[0]
            n = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id=%s AND chunk_kind='paragraph'",
                (draft_id,),
            ).fetchone()[0]
        assert meta["cast"] == "reading"
        assert meta["voice"] == "bm_george"
        assert n >= 2
        # The paper was actually handed to the model.
        user_turn = client.calls[0][1]["content"]
        assert "single-atom palladium" in user_turn
        assert paper.id is not None

    def test_news_ref_is_not_consumed_by_the_compose_lanes(self, store: Any) -> None:
        # A news wire on its own no longer gives the compose anything (folded
        # into the narrated audio at cast_audio time instead, Workstream B).
        date_tag = f"2999-03-{uuid.uuid4().hex[:2]}"
        news = store.insert_ref(
            kind="news",
            slug=f"briefing-{date_tag}",
            title=f"Morning briefing — {date_tag}",
            meta={"briefing": True, "date": date_tag},
        )
        store.drafts.add_chunks(
            ref_id=news.id,
            chunk_kind="paragraph",
            text="Markets rose. A new catalyst paper landed.",
            split=True,
            kind="news",
        )
        client = _FakeClient("unused")
        out = build_reading_briefing(store, client=client, date_tag=date_tag)
        assert out is None  # a news-only date has no lane material now
        assert client.calls == []

    def test_sources_are_linked_from_the_draft(self, store: Any) -> None:
        date_tag = f"2026-09-{uuid.uuid4().hex[:2]}"
        # A news wire (present, but no longer consumed by the compose lane —
        # Workstream B) alongside an overnight paper the brief actually draws on.
        news = store.insert_ref(
            kind="news",
            slug=f"briefing-{date_tag}",
            title="wire",
            meta={"briefing": True, "date": date_tag},
        )
        store.drafts.add_chunks(
            ref_id=news.id,
            chunk_kind="paragraph",
            text="A new catalyst paper landed.",
            split=True,
            kind="news",
        )
        paper = store.insert_ref(
            kind="paper",
            slug=f"paper-{uuid.uuid4().hex[:8]}",
            title="Single-atom Pd catalyses ammonia synthesis at 1 bar",
            meta={"abstract": "We report a single-atom palladium catalyst."},
        )
        client = _FakeClient("Morning.\n\nA paper landed.\n\nOn to the quests.")

        draft_id = build_reading_briefing(store, client=client, date_tag=date_tag)
        assert draft_id is not None

        with store.pool.connection() as conn:
            rels = {
                r[0]
                for r in conn.execute(
                    "SELECT relation FROM links WHERE src_ref_id=%s AND dst_ref_id=%s",
                    (draft_id, paper.id),
                ).fetchall()
            }
            news_rels = {
                r[0]
                for r in conn.execute(
                    "SELECT relation FROM links WHERE src_ref_id=%s AND dst_ref_id=%s",
                    (draft_id, news.id),
                ).fetchall()
            }
        # The paper the brief drew on is reachable from the draft for later use.
        assert rels == {"cites"}
        # The news wire is no longer consumed by the compose lane (folded into
        # the narrated audio instead) — so no link is written for it here.
        assert news_rels == set()

    def test_per_paragraph_finding_cites(self, store: Any) -> None:
        date_tag = f"2026-07-{uuid.uuid4().hex[:2]}"
        f1 = store.insert_ref(kind="finding", slug=None, title="Cu138X2 rule")
        f2 = store.insert_ref(kind="finding", slug=None, title="Gd SA NiO400")
        bogus = f2.id + 999999
        client = _FakeClient(
            f"Opening.\n\nCopper rule holds [fi{f1.id}].\n\n"
            f"Gadolinium next [fi{f2.id}] and a ghost [fi{bogus}]."
        )
        draft_id = build_reading_briefing(store, client=client, date_tag=date_tag)
        assert draft_id is not None
        # The composer was handed the handles.
        assert f"[fi{f1.id}]" in client.calls[0][1]["content"]
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT l.dst_ref_id, c.text FROM links l "
                "JOIN chunks c ON c.chunk_id = l.src_chunk_id "
                "WHERE l.src_ref_id=%s AND l.relation='cites' "
                "AND l.dst_ref_id = ANY(%s)",
                (draft_id, [f1.id, f2.id, bogus]),
            ).fetchall()
            ghost = conn.execute(
                "SELECT COUNT(*) FROM links WHERE src_ref_id=%s AND dst_ref_id=%s",
                (draft_id, bogus),
            ).fetchone()
        by_dst = {r[0]: r[1] for r in rows}
        assert set(by_dst) == {f1.id, f2.id}
        assert f"[fi{f1.id}]" in by_dst[f1.id]
        assert f"[fi{f2.id}]" in by_dst[f2.id]
        assert ghost[0] == 0
        assert f"[fi{bogus}]" not in by_dst[f2.id]

    def test_unsupplied_existing_finding_is_removed_before_storage(
        self, store: Any
    ) -> None:
        supplied = store.insert_ref(kind="finding", slug=None, title="Supplied result")
        unrelated = store.insert_ref(
            kind="finding", slug=None, title="Unrelated result"
        )
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET updated_at = now() - interval '30 days' WHERE ref_id=%s",
                (unrelated.id,),
            )
            conn.commit()
        client = _FakeClient(
            f"Opening.\n\nFirst result [fi{supplied.id}][fi{supplied.id}].\n\n"
            f"Again [fi{supplied.id}]. Unrelated [fi{unrelated.id}]."
        )
        draft_id = build_reading_briefing(
            store, client=client, date_tag=f"cite-check-{uuid.uuid4().hex[:8]}"
        )
        assert draft_id is not None
        assert f"[fi{supplied.id}]" in client.calls[0][1]["content"]
        assert f"[fi{unrelated.id}]" not in client.calls[0][1]["content"]
        with store.pool.connection() as conn:
            chunks = conn.execute(
                "SELECT chunk_id, text FROM chunks WHERE ref_id=%s AND ord>=0 ORDER BY ord",
                (draft_id,),
            ).fetchall()
            links = conn.execute(
                "SELECT src_chunk_id, dst_ref_id FROM links "
                "WHERE src_ref_id=%s AND relation='cites' AND src_chunk_id IS NOT NULL",
                (draft_id,),
            ).fetchall()
            meta = conn.execute(
                "SELECT meta FROM refs WHERE ref_id=%s", (draft_id,)
            ).fetchone()[0]
        paragraphs = [
            (cid, text) for cid, text in chunks if text and text != "Opening."
        ]
        assert len(paragraphs) == 2
        assert all(f"[fi{unrelated.id}]" not in text for _, text in paragraphs)
        assert all(f"[fi{supplied.id}]" in text for _, text in paragraphs)
        assert set(links) == {(cid, supplied.id) for cid, _ in paragraphs}
        assert len(links) == 2  # repeated markers dedupe within each paragraph
        assert meta["cite_render"] == "rail"

    def test_idempotent_second_call_skips_compose(self, store: Any) -> None:
        date_tag = f"2026-08-{uuid.uuid4().hex[:2]}"
        store.insert_ref(
            kind="paper",
            slug=f"paper-{uuid.uuid4().hex[:8]}",
            title="Idempotency-test paper",
            meta={"abstract": "An abstract."},
        )
        c1 = _FakeClient("First.\n\nSecond.")
        first = build_reading_briefing(store, client=c1, date_tag=date_tag)
        assert first is not None

        c2 = _FakeClient("SHOULD NOT BE USED")
        second = build_reading_briefing(store, client=c2, date_tag=date_tag)
        assert second == first
        assert c2.calls == []  # idempotent — no recompose


class TestNewsFoldedIntoNarration:
    """Workstream B: the news wire is prepended at narration time
    (``cast_audio._news_lead_in``), not re-consumed by the compose lanes or
    the contract — this is the seam that dropped it."""

    def test_gather_lanes_has_no_news_key(self, store: Any) -> None:
        from precis.reading.briefing_cast import _gather_lanes

        now = datetime.now(UTC)
        lanes, _sources = _gather_lanes(
            store,
            date_tag="2999-02-01",
            cutoff=now - timedelta(hours=_LOOKBACK_HOURS),
            now=now,
        )
        assert "news" not in lanes

    def test_contract_has_no_news_bullet(self) -> None:
        from precis.reading.briefing_cast import _MORNING_CONTRACT

        assert "NEWS:" not in _MORNING_CONTRACT


class _AlertLaneStore:
    """A minimal store exercising only the alert-recency filter: every other
    ``list_refs`` call (paper/draft/finding) degrades to empty so the "system
    activity" lane's output is driven solely by the mocked alert list."""

    def list_refs(self, *, kind: str, **kwargs: Any) -> list[Any]:
        return []


def _alert(title: str, severity: str, updated_at: datetime) -> dict[str, Any]:
    return {
        "ref_id": 1,
        "title": title,
        "source": "nursery:test",
        "severity": severity,
        "detail": "",
        "subject_ref_id": None,
        "seen_count": 1,
        "created_at": updated_at,
        "updated_at": updated_at,
    }


class TestAlertRecencyLane:
    """The "open alerts" lane must not re-narrate a month-old hygiene nudge as
    if it were overnight news (the 2026-06-26 stuck-doable incident) — but a
    critical/warn alert always narrates regardless of age."""

    _NOW = datetime(2026, 7, 22, tzinfo=UTC)
    _CUTOFF = _NOW - timedelta(hours=_LOOKBACK_HOURS)

    def test_fresh_critical_included_even_if_old(self, monkeypatch: Any) -> None:
        old_critical = _alert(
            "dead-worker: agent on maple", "critical", self._NOW - timedelta(days=30)
        )
        monkeypatch.setattr(
            "precis.alerts.list_open_alerts", lambda store, limit=200: [old_critical]
        )
        out = _lane_system_activity(
            _AlertLaneStore(), cutoff=self._CUTOFF, now=self._NOW
        )
        assert "dead-worker" in out

    def test_fresh_info_included(self, monkeypatch: Any) -> None:
        fresh_info = _alert(
            "stuck-doable: recent nudge", "info", self._NOW - timedelta(hours=2)
        )
        monkeypatch.setattr(
            "precis.alerts.list_open_alerts", lambda store, limit=200: [fresh_info]
        )
        out = _lane_system_activity(
            _AlertLaneStore(), cutoff=self._CUTOFF, now=self._NOW
        )
        assert "stuck-doable" in out

    def test_stale_info_excluded(self, monkeypatch: Any) -> None:
        stale_info = _alert(
            "stuck-doable: month-old nudge", "info", self._NOW - timedelta(days=26)
        )
        monkeypatch.setattr(
            "precis.alerts.list_open_alerts", lambda store, limit=200: [stale_info]
        )
        out = _lane_system_activity(
            _AlertLaneStore(), cutoff=self._CUTOFF, now=self._NOW
        )
        assert "stuck-doable" not in out
        assert out == ""  # nothing else in the lane either

    def test_env_override_widens_the_window(self, monkeypatch: Any) -> None:
        borderline_info = _alert(
            "orphan: still counts", "info", self._NOW - timedelta(hours=30)
        )
        monkeypatch.setattr(
            "precis.alerts.list_open_alerts", lambda store, limit=200: [borderline_info]
        )
        monkeypatch.delenv("PRECIS_BRIEF_ALERT_STALE_HOURS", raising=False)
        out_default = _lane_system_activity(
            _AlertLaneStore(), cutoff=self._CUTOFF, now=self._NOW
        )
        assert out_default == ""  # 30h old > the 24h default window

        monkeypatch.setenv("PRECIS_BRIEF_ALERT_STALE_HOURS", "48")
        out_widened = _lane_system_activity(
            _AlertLaneStore(), cutoff=self._CUTOFF, now=self._NOW
        )
        assert "orphan" in out_widened


# ── doctor-report health line (docs/backlog/doctor-tick-report.md item 4) ──


def _fake_doctor_report(body: str = "## Classification\nall green") -> DoctorReport:
    return DoctorReport(
        ref_id=1,
        created_at=datetime(2026, 8, 23, tzinfo=UTC),
        headline="Doctor report — 2026-08-23",
        body=body,
    )


class TestDoctorReportLine:
    """One health line sourced from the latest fresh doctor report,
    degrading to empty (byte-identical output to before this line
    existed) on absence or any read failure — the same posture as the
    open-alerts block above."""

    _NOW = datetime(2026, 8, 23, 12, tzinfo=UTC)
    _CUTOFF = _NOW - timedelta(hours=_LOOKBACK_HOURS)

    def test_line_appears_when_report_is_fresh(self, monkeypatch: Any) -> None:
        monkeypatch.setattr(
            "precis.workers.doctor_report.latest_report",
            lambda store, max_age=None: _fake_doctor_report(),
        )
        out = _lane_system_activity(
            _AlertLaneStore(), cutoff=self._CUTOFF, now=self._NOW
        )
        assert "Doctor report:" in out
        assert "all green" in out

    def test_absent_report_leaves_output_unchanged(self, monkeypatch: Any) -> None:
        """No doctor draft at all — the real ``latest_report`` call raises
        against the bare ``_AlertLaneStore`` fake (no ``.pool``), which must
        degrade to exactly today's output rather than propagate."""
        out = _lane_system_activity(
            _AlertLaneStore(), cutoff=self._CUTOFF, now=self._NOW
        )
        assert out == ""

    def test_lookup_failure_degrades_to_empty(self, monkeypatch: Any) -> None:
        def _boom(store: Any, max_age: Any = None) -> Any:
            raise RuntimeError("doctor store unreachable")

        monkeypatch.setattr("precis.workers.doctor_report.latest_report", _boom)
        out = _lane_system_activity(
            _AlertLaneStore(), cutoff=self._CUTOFF, now=self._NOW
        )
        assert out == ""

    def test_doctor_report_line_prefers_first_body_paragraph(self) -> None:
        report = _fake_doctor_report(body="## Diagnosis\nembed backlog draining")
        # Internal newlines are flattened: the lane renders each part as a
        # single `- ` bullet, so a surviving `\n` would leak an un-bulleted
        # continuation line into the brief. The heading names the section.
        assert _doctor_report_line(report) == "Diagnosis: embed backlog draining"

    def test_doctor_report_line_skips_a_heading_only_lead_paragraph(self) -> None:
        # The real report shape since the 2026-09-18 preamble strip: the
        # section heading is its own paragraph, then a bullet list. The old
        # first-paragraph read produced the bare word "Classification".
        body = (
            "## Classification\n\n"
            "- **maple job_claude_inproc handler** — broken pass (P0): dark.\n"
            "- **embed_batch** — noisy-but-working.\n\n"
            "## Diagnosis\n\n- upstream healthy."
        )
        report = _fake_doctor_report(body=body)
        assert _doctor_report_line(report) == (
            "Classification: **maple job_claude_inproc handler** — "
            "broken pass (P0): dark."
        )

    def test_doctor_report_line_falls_back_to_headline_when_body_empty(self) -> None:
        report = _fake_doctor_report(body="")
        assert _doctor_report_line(report) == "Doctor report — 2026-08-23"

    def test_doctor_report_line_truncates_long_bodies(self) -> None:
        report = _fake_doctor_report(body="x" * 500)
        line = _doctor_report_line(report)
        assert len(line) <= 241  # cap + ellipsis
        assert line.endswith("…")


# ── gr690199: length calibration, cluster lane, quest depth, hygiene ──────


class _SequenceClient:
    """An LLM fake that returns a different text per call (and cycles the
    last one) — the under-80% re-prompt needs distinguishable responses."""

    def __init__(self, *texts: str) -> None:
        self._texts = texts or ("",)
        self.calls: list[Any] = []

    def complete(self, messages: list[dict[str, str]]) -> Any:
        self.calls.append(messages)
        text = self._texts[min(len(self.calls) - 1, len(self._texts) - 1)]
        return SimpleNamespace(text=text, total_tokens=5)


class _DriftingClient:
    """An LLM fake that behaves like the real model the calibration fixes:
    the first draft of a lane lands at ~65% of the word ask (the observed
    13-min-vs-20 drift), the re-prompt at ~95% — so the ±15% assertion
    exercises the floor + re-prompt mechanism instead of a fake that
    obeys the budget by construction."""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    def complete(self, messages: list[dict[str, str]]) -> Any:
        self.calls.append(messages)
        import re

        m = re.search(r"roughly (\d+) words", messages[-1]["content"])
        n = int(m.group(1)) if m else 100
        frac = 0.95 if "ran about" in messages[-1]["content"] else 0.65
        return SimpleNamespace(text=" ".join(["word"] * int(n * frac)), total_tokens=5)


class _FracClient:
    """Answers every ask at a fixed fraction of its last stated word count
    (``first`` for the opening ask, ``later`` for any retry/tighten/deepen)."""

    def __init__(self, first: float, later: float) -> None:
        self.first, self.later = first, later
        self.calls: list[Any] = []

    def complete(self, messages: list[dict[str, str]]) -> Any:
        import re

        self.calls.append(messages)
        content = messages[-1]["content"]
        n = int(re.findall(r"(?:roughly|about) (\d+)[ -]word", content)[-1])
        frac = (
            self.first
            if content.startswith("Today is") and "Write ONLY" in content
            else self.later
        )
        return SimpleNamespace(text=" ".join(["word"] * int(n * frac)), total_tokens=5)


class TestAggregateBounds:
    """Review fix: the whole brief stays inside 17–23 min (0.85–1.15 of
    budget) even when every lane lands just over its own 80% floor or
    the model overshoots."""

    _LANES = {
        "system": "system material " * 20,
        "reading": "reading material " * 120,
        "recall": "recall " * 120,
    }

    def test_stubbornly_short_lanes_are_deepened_to_the_floor(self) -> None:
        from precis.reading.briefing_cast import _compose, _word_count
        from precis.reading.cast_common import CAST_PROFILES, word_budget

        profile = CAST_PROFILES["reading"]
        # 80% passes each lane's own floor (no per-lane retry) → 2400 total.
        client = _FracClient(0.8, 1.0)
        script = _compose(client, self._LANES, date_tag="d", profile=profile)
        assert _word_count(script) >= 0.85 * word_budget(profile)
        initial = [call[0]["content"] for call in client.calls[: len(self._LANES)]]
        retries = client.calls[len(self._LANES) :]
        assert retries
        assert any("middle section" in call[0]["content"] for call in retries)
        for call in retries:
            assert call[0]["role"] == "system"
            assert call[0]["content"] in initial

    def test_overlong_lanes_are_capped(self) -> None:
        from precis.reading.briefing_cast import _compose, _word_count
        from precis.reading.cast_common import CAST_PROFILES, word_budget

        profile = CAST_PROFILES["reading"]
        client = _FracClient(1.5, 1.5)  # never tightens
        script = _compose(client, self._LANES, date_tag="d", profile=profile)
        assert _word_count(script) <= 1.15 * word_budget(profile)


class TestSegmentedCompose:
    """gr690199 A1 — the brief's word budget is split across lanes
    proportionally, thin lanes re-prompt once, rendered minutes are logged."""

    def test_lane_budgets_split_proportionally_and_skip_dead_lanes(self) -> None:
        from precis.reading.briefing_cast import _lane_budgets

        lanes = {"a": "x" * 3000, "b": "y" * 1000, "c": "   "}
        budgets = _lane_budgets(lanes, 3000)
        assert "c" not in budgets  # empty lanes get no budget
        assert budgets["a"] == 2175  # floor plus 3/4 of the remainder
        assert budgets["b"] == 825

    def test_lane_budgets_floor_a_thin_lane(self) -> None:
        from precis.reading.briefing_cast import _LANE_MIN_WORDS, _lane_budgets

        lanes = {"fat": "x" * 9900, **{f"thin-{i}": "y" for i in range(4)}}
        budgets = _lane_budgets(lanes, 3000)
        assert min(budgets.values()) == _LANE_MIN_WORDS
        assert sum(budgets.values()) == 3000

    def test_underfilled_section_reprompts_once_and_keeps_the_longer(self) -> None:
        from precis.reading.briefing_cast import _render_lane_section

        client = _SequenceClient("too thin", " ".join(["full"] * 900))
        out = _render_lane_section(
            client,
            system="s",
            date_tag="2026-07-21",
            key="reading",
            material="material",
            budget=1000,
            first=True,
        )
        # 2 words < 80% of 1000 → exactly one re-prompt; the fuller draft wins.
        assert len(client.calls) == 2
        assert out.split() == ["full"] * 900
        # The retry names the shortfall.
        assert "too thin" in client.calls[1][1]["content"]

    def test_filled_section_never_reprompts(self) -> None:
        from precis.reading.briefing_cast import _render_lane_section

        client = _SequenceClient(" ".join(["ok"] * 850))
        out = _render_lane_section(
            client,
            system="s",
            date_tag="d",
            key="recall",
            material="m",
            budget=1000,
            first=False,
        )
        assert len(client.calls) == 1  # 850 ≥ 80% of 1000 → no retry
        assert out.split() == ["ok"] * 850

    def test_empty_completion_reprompts(self) -> None:
        """An EMPTY first completion is the extreme under-write — it must
        earn the same one re-prompt as a thin one (gr690199 A1 review)."""
        from precis.reading.briefing_cast import _render_lane_section

        client = _SequenceClient("", " ".join(["full"] * 900))
        out = _render_lane_section(
            client,
            system="s",
            date_tag="d",
            key="quest",
            material="m",
            budget=1000,
            first=False,
        )
        assert len(client.calls) == 2
        assert out.split() == ["full"] * 900

    def test_segmented_compose_hits_the_minute_target(self) -> None:
        """Measure the synthesized fixture's duration from its PCM frames."""
        import io
        import shutil
        import subprocess
        import wave

        import pytest

        from precis.draft.narrate import speakable

        engine = shutil.which("espeak-ng")
        if engine is None:
            pytest.skip("eSpeak NG is required to render the speech fixture")
        from precis.reading.briefing_cast import _compose
        from precis.reading.cast_common import CAST_PROFILES

        profile = CAST_PROFILES["reading"]  # 20 min at 150 wpm → 3000 words
        lanes = {
            "system": "system material " * 100,  # 2000 chars
            "reading": "reading material " * 68,  # ~1150 chars
            "recall": "recall " * 120,  # ~840 chars
        }
        client = _DriftingClient()
        script = _compose(client, lanes, date_tag="d", profile=profile)

        # One write + one floor re-prompt per live lane.
        assert len(client.calls) == 2 * len(lanes)
        # eSpeak's setting of 115 gives this fixture approximately 150
        # spoken words per minute. A first-pass-only script still falls short.
        pcm = subprocess.run(
            [engine, "-s", "115", "--stdin", "--stdout"],
            input=speakable(script).encode("utf-8"),
            capture_output=True,
            check=True,
        ).stdout
        with wave.open(io.BytesIO(pcm), mode="rb") as audio:
            audio_bytes = audio.readframes(audio.getnframes())
            frames = len(audio_bytes) // (audio.getsampwidth() * audio.getnchannels())
            rendered_minutes = frames / audio.getframerate() / 60
        assert 17.0 <= rendered_minutes <= 23.0, rendered_minutes

    def test_small_budget_stays_a_single_call(self) -> None:
        import dataclasses

        from precis.reading.briefing_cast import _compose
        from precis.reading.cast_common import CAST_PROFILES

        profile = dataclasses.replace(CAST_PROFILES["reading"], target_minutes=2)
        lanes = {"a": "lane a", "b": "lane b"}
        client = _FakeClient("one call")
        script = _compose(client, lanes, date_tag="d", profile=profile)
        assert len(client.calls) == 1  # under the single-call ceiling
        assert script == "one call"


class TestClusterStatusLane:
    """gr690199 A3 — narrate the composed health read's amber lines (the
    non-ok, warn-severity checks) and nothing else: never the green rows,
    never info-severity hygiene, never open alerts (the system-activity
    lane names those), and NOT filtered on the ``live`` flag — a degraded
    live-re-probed row is the freshest news this lane carries."""

    def _panel(self) -> dict[str, Any]:
        return {
            # A snapshot exists (the digest has run) — the lane reads the
            # composed briefing, not raw probes on a fresh install.
            "snapshot_age_hours": 0.5,
            "checks": [
                {
                    "name": "check-amber-one",
                    "status": "stale",
                    "severity": "warn",
                    "detail": "last run 3h ago",
                    "live": False,
                },
                {
                    "name": "check-green",
                    "status": "ok",
                    "severity": "warn",
                    "detail": "fine",
                    "live": False,
                },
                {
                    "name": "check-info-only",
                    "status": "stale",
                    "severity": "info",
                    "detail": "hygiene",
                    "live": False,
                },
                {
                    "name": "check-live-degraded",
                    "status": "stale",
                    "severity": "warn",
                    "detail": "live re-probe just went stale",
                    "live": True,
                },
            ],
            "open_critical": [{"ref_id": 1, "title": "alert-critical-down"}],
        }

    def test_amber_lines_only_and_live_degraded_counts(
        self, store: Any, monkeypatch: Any
    ) -> None:
        import precis.workers.health_digest as hd
        from precis.reading.briefing_cast import _lane_cluster_status

        monkeypatch.setattr(hd, "health_panel", lambda s, **kw: self._panel())
        out = _lane_cluster_status(store)
        assert "check-amber-one" in out
        assert "last run 3h ago" in out
        # A degraded LIVE row is narrated (health_panel overlays live re-probes
        # on the snapshot; filtering `live` would drop the freshest amber).
        assert "check-live-degraded" in out
        # Green rows, info-severity rows, and open critical alerts stay out —
        # the alerts are the system-activity lane's feed, not this lane's.
        assert "check-green" not in out
        assert "check-info-only" not in out
        assert "alert-critical-down" not in out
        assert "CRITICAL" not in out
        assert "amber" in out.lower()  # the lane is labelled amber-only

    def test_idle_signal_appears_only_in_utilisation(
        self, store: Any, monkeypatch: Any
    ) -> None:
        import precis.workers.health_digest as hd
        from precis.reading.briefing_cast import _lane_cluster_status

        panel = self._panel()
        panel["checks"].append(
            {
                "name": "lanes_idle_beside_queue",
                "status": "stale",
                "severity": "warn",
                "detail": "snapshot idle lanes",
            }
        )
        monkeypatch.setattr(hd, "health_panel", lambda store: panel)
        monkeypatch.setattr(
            hd, "_cluster_utilisation_lines", lambda store, cap: ["live idle lanes"]
        )
        assert hd.health_briefing(store, panel=panel)["utilisation"] == [
            "live idle lanes"
        ]
        out = _lane_cluster_status(store)
        assert out.count("live idle lanes") == 1
        assert "snapshot idle lanes" not in out

    def test_all_green_is_silent(self, store: Any, monkeypatch: Any) -> None:
        import precis.workers.health_digest as hd
        from precis.reading.briefing_cast import _lane_cluster_status

        monkeypatch.setattr(
            hd,
            "health_panel",
            lambda s, **kw: {
                "snapshot_age_hours": 0.5,
                "checks": [
                    {
                        "name": "c",
                        "status": "ok",
                        "severity": "warn",
                        "detail": "",
                        "live": False,
                    }
                ],
                "open_critical": [],
            },
        )
        assert _lane_cluster_status(store) == ""

    def test_no_snapshot_or_panel_failure_is_silent(
        self, store: Any, monkeypatch: Any
    ) -> None:
        import precis.workers.health_digest as hd
        from precis.reading.briefing_cast import _lane_cluster_status

        def _boom(s: Any, **kw: Any) -> dict[str, Any]:
            raise RuntimeError("no snapshot table")

        monkeypatch.setattr(hd, "health_panel", _boom)
        assert _lane_cluster_status(store) == ""

    def test_no_snapshot_means_no_composed_briefing(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """A fresh install (no eval snapshot) shows only raw live probes —
        there is no composed briefing yet, so the lane stays silent rather
        than narrate raw probe rows as the digest's amber lines."""
        import precis.workers.health_digest as hd
        from precis.reading.briefing_cast import _lane_cluster_status

        panel = self._panel()
        panel["snapshot_age_hours"] = None
        monkeypatch.setattr(hd, "health_panel", lambda s, **kw: panel)
        assert _lane_cluster_status(store) == ""


class TestQuestReportDepth:
    """gr690199 A2 — an active quest's paragraph reports the newest finding
    and the open need, alongside the existing momentum/latest deed."""

    def test_momentum_counts_deeds_from_the_past_seven_days(self, store: Any) -> None:
        from precis.quest.gaps import quest_momentum
        from precis.quest.logbook import LOG_KIND
        from precis.reading.briefing_cast import _quest_report

        quest = store.insert_ref(kind="quest", slug=None, title="Track catalyst tests")
        with store.pool.connection() as conn:
            for order, days in enumerate((6, 8)):
                conn.execute(
                    "INSERT INTO chunks "
                    "(ref_id, set_by, ord, chunk_kind, text, meta, created_at) "
                    "VALUES (%s, 'system', %s, %s, 'A result', "
                    "'{\"entry_type\": \"result\"}'::jsonb, now() - %s * interval '1 day')",
                    (quest.id, order, LOG_KIND, days),
                )
            conn.commit()

        assert quest_momentum(store, quest.id).recent_entries == 2
        out = _quest_report(store, quest, status="active")
        assert "momentum this past week" in out
        assert "1 deed" in out
        assert "2 deeds" not in out

    def test_newest_finding_and_open_need(self, store: Any) -> None:
        from precis.reading.briefing_cast import _quest_report
        from tests._refs import insert_gripe
        from tests.workers._helpers import seed_chunk

        quest = store.insert_ref(
            kind="quest", slug=None, title="Hunt ammonia catalysts"
        )
        old_finding = store.insert_ref(
            kind="finding", slug=None, title="Cu138 older result"
        )
        new_finding = store.insert_ref(
            kind="finding", slug=None, title="Pd single-atom rule"
        )
        for f in (old_finding, new_finding):
            store.add_link(src_ref_id=f.id, dst_ref_id=quest.id, relation="serves")
        # Make the newest finding unambiguously the newest.
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET created_at = now() - interval '3 days' "
                "WHERE ref_id = %s",
                (old_finding.id,),
            )
            conn.commit()

        gripe = insert_gripe(store, "needs a tool")  # ref + STATUS tag, one tx
        seed_chunk(
            store,
            ref_id=gripe.id,
            ord=0,
            chunk_kind="gripe_body",
            text=f"quest-need: qu{quest.id} vector-math-tool\nmore detail",
        )
        store.add_link(src_ref_id=gripe.id, dst_ref_id=quest.id, relation="blocks")

        out = _quest_report(store, quest, status="active")

        assert "newest finding" in out
        assert "Pd single-atom rule" in out
        assert "Cu138 older result" not in out  # only the newest
        assert "open need" in out
        assert "vector-math-tool" in out


class TestCastChunkHygiene:
    """gr690199 A4 — every daily-cast paragraph is stamped ``no_index`` so
    the ephemeral script stays out of the search indexes."""

    def test_composed_brief_chunks_carry_no_index(self, store: Any) -> None:
        date_tag = f"2026-07-{uuid.uuid4().hex[:2]}"
        store.insert_ref(
            kind="paper",
            slug=f"paper-{uuid.uuid4().hex[:8]}",
            title="Pd catalysis",
            meta={"abstract": "catalyst abstract"},
        )
        client = _FakeClient("Morning.\n\nA paper landed.\n\nGo gently.")
        draft_id = build_reading_briefing(store, client=client, date_tag=date_tag)
        assert draft_id is not None
        assert not store.chunks.search_chunks_lexical(q="gently", scope_ref_id=draft_id)
        with store.pool.connection() as conn:
            metas = [
                r[0]
                for r in conn.execute(
                    "SELECT meta FROM chunks WHERE ref_id=%s", (draft_id,)
                ).fetchall()
            ]
        assert metas
        assert all((m or {}).get("no_index") == "true" for m in metas)


def test_section_system_prompt_matches_the_section_ask() -> None:
    """Every lane call's system prompt carries ITS section budget and role —
    not the whole-episode 3000-word ask or the 'open the brief' line."""
    from precis.reading.briefing_cast import _section_system
    from precis.reading.cast_common import CAST_PROFILES

    profile = CAST_PROFILES["reading"]
    mid = _section_system("", profile=profile, label="recall", budget=640, first=False)
    assert "about 640 words" in mid
    assert "3000 words" not in mid
    assert "middle section" in mid and "Open by orienting" not in mid
    assert "SECTION MODE" in mid
    first = _section_system("", profile=profile, label="x", budget=500, first=True)
    assert "OPENS the brief" in first
