"""Tests for the quest-loop anti-spin fixes (2026-07-17).

The loop's first live run fixated: one quest minted ~10 restatements of a single
hypothesis, which the allocator rated "active" (activity, not progress) and so
kept re-picking until the 12-tick cool. These cover the coupled fix:

* **cascade** — the progress clock resets on *any* external progress (a new
  ``result`` / a resolved hypothesis — a supported answer for a legacy
  logbook entry, or (gr674775) a ``STATUS:refuted`` stamp or dialectic
  ``settle`` on a served hypothesis finding — / an acquired paper / an
  anchored dialectic advance), not just a compute frontier gain, so a
  reasoning-only spin is now legible to it — and (gr626871) a bare ``by=agent``
  ``dead-end`` is restatement, not a resolution: only a *supported* kill
  closes a hypothesis — and (td629287) an ``experiment`` rewrite counts
  only when its discriminating-parameter signature is one the quest has
  not proposed before, so paraphrase sweeps earn nothing;
* **allocator** — the score's activity term is replaced by a geometric
  ``progress_factor`` (a spinner decays) plus an anti-starvation ``aging`` bonus
  (a long-waiting quest rises), i.e. weighted round-robin;
* **tick** — a near-duplicate ``hypothesis`` is dropped, and a ``searches``
  action links held papers as servers (the grounding half of the loop).

Runs against real PG (the ``store`` fixture).
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

from precis.dispatch import Hub
from precis.handlers.quest import QuestHandler
from precis.quest import allocator as alloc
from precis.quest import cascade
from precis.quest.logbook import append_entry
from precis.quest.tick import run_quest_tick


def _mk_quest(store: Any, text: str, *, prio: str | None = None) -> int:
    h = QuestHandler(hub=Hub(store=store))
    resp = h.put(text=text, tags=[prio] if prio else None)
    m = re.search(r"\bqu(\d+)\b", resp.body)
    assert m is not None, resp.body
    return int(m.group(1))


def _ticks_since(store: Any, qid: int) -> int:
    ref = store.get_ref(kind="quest", id=qid)
    return int((ref.meta or {}).get("ticks_since_frontier_improve", 0) or 0)


def _fake_dispatch(payload: dict[str, Any]) -> Any:
    def _d(_req: Any) -> Any:
        return SimpleNamespace(
            data=payload, text="", error=None, cost_usd=0.0, paused=False
        )

    return _d


# ── cascade: broadened progress signal ────────────────────────────────


class TestBroadenedProgress:
    def test_pure_reasoning_climbs_the_stall_clock(self, store: Any) -> None:
        qid = _mk_quest(store, "A reasoning quest")
        append_entry(store, qid, text="a thought", entry_type="note", by="agent")
        cascade.update_cascade_state(store, qid, reviewed=False)
        append_entry(store, qid, text="another thought", entry_type="note", by="agent")
        cascade.update_cascade_state(store, qid, reviewed=False)
        # No external evidence → the clock only climbs.
        assert _ticks_since(store, qid) >= 2

    def test_a_result_entry_is_progress(self, store: Any) -> None:
        qid = _mk_quest(store, "A quest that lands a result")
        append_entry(store, qid, text="a thought", entry_type="note", by="agent")
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) >= 1
        append_entry(store, qid, text="measured X=1.2", entry_type="result", by="agent")
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) == 0  # reset by the new result

    def test_resolving_a_hypothesis_is_progress(self, store: Any) -> None:
        qid = _mk_quest(store, "A quest with an open hypothesis")
        append_entry(
            store, qid, text="H: yield rises", entry_type="hypothesis", by="agent"
        )
        cascade.update_cascade_state(store, qid, reviewed=False)
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) >= 1
        # A *supported* dead-end resolves the open hypothesis (not a
        # `result`, so this isolates the resolved-hypothesis signal) →
        # progress.
        append_entry(
            store,
            qid,
            text="ruled out — [pc1] reports the opposite slope",
            entry_type="dead-end",
            by="agent",
        )
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) == 0

    def test_a_bare_agent_dead_end_does_not_resolve(self, store: Any) -> None:
        # gr626871: an uncited `by=agent` dead-end is restatement, not a
        # kill — the paraphrase-sweep hole where a tick "closed" its open
        # questions in new words each cycle and reset the stall clock
        # forever.
        qid = _mk_quest(store, "A quest with an open hypothesis")
        append_entry(
            store, qid, text="H: yield rises", entry_type="hypothesis", by="agent"
        )
        cascade.update_cascade_state(store, qid, reviewed=False)
        append_entry(
            store,
            qid,
            text="ruled out on reflection",
            entry_type="dead-end",
            by="agent",
        )
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) == 2
        # …and the hypothesis still reads open downstream.
        from precis.quest.gaps import _open_hypotheses

        assert _open_hypotheses(store, qid) == ["H: yield rises"]

    def test_a_human_dead_end_resolves(self, store: Any) -> None:
        # The gate is on the model's own narration: a human/operator kill
        # (or anything not `by=agent`) is trusted without an anchor.
        qid = _mk_quest(store, "A quest with an open hypothesis")
        append_entry(
            store, qid, text="H: yield rises", entry_type="hypothesis", by="agent"
        )
        cascade.update_cascade_state(store, qid, reviewed=False)
        append_entry(store, qid, text="ruled out", entry_type="dead-end", by="human")
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) == 0

    def test_a_refuted_hypothesis_finding_is_progress(self, store: Any) -> None:
        # gr674775 review (td674960): the count the stall clock reads must
        # cover the finding leg too — a served hypothesis finding that is
        # refuted drops it exactly like a supported answer drops a legacy
        # entry. Legacy-only counting never saw the resolution.
        from precis.store import Tag
        from tests.test_quest_gaps import _mint_hypothesis

        qid = _mk_quest(store, "A quest with a hypothesis finding")
        fid = _mint_hypothesis(store)
        store.add_link(src_ref_id=fid, dst_ref_id=qid, relation="serves")
        assert cascade._n_open_hypotheses(store, qid) == 1
        cascade.update_cascade_state(store, qid, reviewed=False)
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) >= 1
        store.add_tag(fid, Tag.closed("STATUS", "refuted"), set_by="system")
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) == 0

    def test_a_dialectic_settle_resolves_the_finding_count(self, store: Any) -> None:
        # The tick's own `settle` op is the other settlement signal — the
        # count drops when the finding is settled with or without a refutation
        # stamp. (The settle also stamps a milestone, so the count is
        # asserted directly rather than through the stall clock.)
        from precis.quest.dossier import apply_dialectic_op
        from tests.test_quest_gaps import _mint_hypothesis

        qid = _mk_quest(store, "A quest with a settled hypothesis")
        fid = _mint_hypothesis(store)
        store.add_link(src_ref_id=fid, dst_ref_id=qid, relation="serves")
        assert cascade._n_open_hypotheses(store, qid) == 1
        assert apply_dialectic_op(
            store,
            qid,
            {
                "op": "settle",
                "verdict": "supported",
                "hypothesis": f"fi{fid}",
                "text": "settled — [st1] showed the barrier is low",
            },
        )
        assert cascade._n_open_hypotheses(store, qid) == 0

    def test_a_fi_pointer_does_not_double_count_or_linger(self, store: Any) -> None:
        # A `hypothesis` logbook entry naming a served finding is a dated
        # pointer, not a second hypothesis: the count sees the finding
        # once, and a refutation drops it even though no *answering*
        # logbook entry could ever land behind the pointer.
        from precis.store import Tag
        from tests.test_quest_gaps import _mint_hypothesis

        qid = _mk_quest(store, "A quest with a pointed-at hypothesis")
        fid = _mint_hypothesis(store)
        store.add_link(src_ref_id=fid, dst_ref_id=qid, relation="serves")
        append_entry(
            store,
            qid,
            text=f"raised hypothesis [fi{fid}] — subsurface H lowers the barrier",
            entry_type="hypothesis",
            by="agent",
        )
        assert cascade._n_open_hypotheses(store, qid) == 1
        store.add_tag(fid, Tag.closed("STATUS", "refuted"), set_by="system")
        assert cascade._n_open_hypotheses(store, qid) == 0

    def test_an_unserved_fi_pointer_keeps_the_legacy_count(self, store: Any) -> None:
        # A pointer whose `fi` does not serve the quest is not governed —
        # the entry still counts under the legacy leg so the question is
        # never silently dropped.
        from tests.test_quest_gaps import _mint_hypothesis

        qid = _mk_quest(store, "A quest with an unlinked pointer")
        fid = _mint_hypothesis(store)  # minted but never serves-linked
        append_entry(
            store,
            qid,
            text=f"raised hypothesis [fi{fid}] — subsurface H lowers the barrier",
            entry_type="hypothesis",
            by="agent",
        )
        assert cascade._n_open_hypotheses(store, qid) == 1

    def test_a_supported_objection_is_progress(self, store: Any) -> None:
        # gr626871 acceptance: a new *supported* objection counts — an
        # anchored dialectic `counter` entry is new evidence, not a sweep.
        from precis.quest.dossier import apply_dialectic_op
        from tests.workers._helpers import seed_ref

        qid = _mk_quest(store, "A quest with a hypothesis")
        fid = seed_ref(store, title="Fe adatom lowers the barrier", kind="finding")
        store.stamp_ref_meta(fid, {"artifact_type": "hypothesis"})
        store.add_link(src_ref_id=fid, dst_ref_id=qid, relation="serves")
        paper_id = seed_ref(store, title="a cited paper", kind="paper")
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) == 1
        assert apply_dialectic_op(
            store,
            qid,
            {
                "op": "counter",
                "hypothesis": f"fi{fid}",
                "text": f"[pa{paper_id}] DFT reports the opposite ordering",
            },
        )
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) == 0

    def test_a_proposed_experiment_is_progress(self, store: Any) -> None:
        # gr626871 acceptance: a proposed test counts. The `experiment`
        # dialectic op lands an entry — and an in-place *revision* of it
        # (the upsert) counts too via the fingerprint, not the count.
        from precis.quest.dossier import apply_dialectic_op
        from tests.workers._helpers import seed_ref

        qid = _mk_quest(store, "A quest with a hypothesis")
        fid = seed_ref(store, title="Fe adatom lowers the barrier", kind="finding")
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert apply_dialectic_op(
            store,
            qid,
            {
                "op": "experiment",
                "hypothesis": f"fi{fid}",
                "text": "anneal Fe–N₄ at 600 K and re-measure",
            },
        )
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) == 0
        # A revision of the proposed test is progress too (sig, not count).
        assert apply_dialectic_op(
            store,
            qid,
            {
                "op": "experiment",
                "hypothesis": f"fi{fid}",
                "text": "anneal Fe–N₄ at 700 K and re-measure",
            },
        )
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) == 0

    def test_repeated_experiment_paraphrases_are_not_progress(self, store: Any) -> None:
        # td629287 (review of td628965): the fingerprint hashed raw text
        # and the upsert accepted ANY nonidentical rewrite, so alternating
        # paraphrases of the SAME proposed test reset the stall clock
        # forever. Now a proposed test counts only via its
        # discriminating-parameter signature — a rewording is refused at
        # apply, and a flip back to an already-proposed signature is not a
        # novel test.
        from precis.quest.dossier import apply_dialectic_op
        from tests.workers._helpers import seed_ref

        qid = _mk_quest(store, "A quest with a hypothesis")
        fid = seed_ref(store, title="Fe adatom lowers the barrier", kind="finding")
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert apply_dialectic_op(
            store,
            qid,
            {
                "op": "experiment",
                "hypothesis": f"fi{fid}",
                "text": "anneal Fe–N₄ at 600 K and re-measure",
            },
        )
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) == 0
        # Same conditions, new words: refused at apply AND earns no credit.
        assert not apply_dialectic_op(
            store,
            qid,
            {
                "op": "experiment",
                "hypothesis": f"fi{fid}",
                "text": "heat the Fe–N4 surface to 600 K, then measure again",
            },
        )
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) == 1
        # A substantive revision (a new condition) still lands and counts.
        assert apply_dialectic_op(
            store,
            qid,
            {
                "op": "experiment",
                "hypothesis": f"fi{fid}",
                "text": "anneal Fe–N₄ at 700 K and re-measure",
            },
        )
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) == 0
        # Alternating back to an ALREADY-PROPOSED test is not an advance:
        # the apply gate compares against the current text (700 K, so the
        # edit lands), but the 600 K signature sits in the seen-set.
        assert apply_dialectic_op(
            store,
            qid,
            {
                "op": "experiment",
                "hypothesis": f"fi{fid}",
                "text": "anneal Fe–N4 at 600 K, re-measuring afterwards",
            },
        )
        cascade.update_cascade_state(store, qid, reviewed=False)
        assert _ticks_since(store, qid) == 1


# ── allocator: progress decay + aging ─────────────────────────────────


class TestProgressAndAging:
    def test_progress_factor_decays_and_floors(self, store: Any) -> None:
        qid = _mk_quest(store, "A quest")
        assert alloc.progress_factor(store, qid) == 1.0  # fresh
        alloc._merge_meta(store, qid, {"ticks_since_frontier_improve": 2})
        assert alloc.progress_factor(store, qid) == alloc.PROGRESS_DECAY**2
        alloc._merge_meta(store, qid, {"ticks_since_frontier_improve": 100})
        assert alloc.progress_factor(store, qid) == alloc.STALL_FLOOR

    def test_stalled_scores_below_fresh_at_equal_priority(self, store: Any) -> None:
        fresh = _mk_quest(store, "Fresh", prio="PRIO:normal")
        stalled = _mk_quest(store, "Stalled", prio="PRIO:normal")
        alloc._merge_meta(store, stalled, {"ticks_since_frontier_improve": 8})
        assert alloc.raw_score(store, fresh) > alloc.raw_score(store, stalled)

    def test_aging_lifts_a_long_waiter(self, store: Any) -> None:
        # Two tried quests with equal smoothed score; the one not picked for
        # many rounds gets the aging bonus and wins the pick.
        recent = _mk_quest(store, "Recently picked", prio="PRIO:normal")
        waiter = _mk_quest(store, "Long waiter", prio="PRIO:normal")
        store.set_setting(alloc._ROUND_KEY, "20")
        alloc._merge_meta(
            store, recent, {"picks": 1, "ewma_score": 0.5, "last_pick_round": 20}
        )
        alloc._merge_meta(
            store, waiter, {"picks": 1, "ewma_score": 0.5, "last_pick_round": 2}
        )
        assert alloc.pick_score(store, waiter) > alloc.pick_score(store, recent)
        pick = alloc.pick_next_quest(store)
        assert pick is not None and pick.quest_id == waiter

    def test_record_pick_advances_round_and_stamps(self, store: Any) -> None:
        qid = _mk_quest(store, "A quest")
        before = alloc._current_round(store)
        alloc._record_pick(store, qid, raw=0.4)
        assert alloc._current_round(store) == before + 1
        ref = store.get_ref(kind="quest", id=qid)
        assert (ref.meta or {}).get("last_pick_round") == before + 1


# ── tick: hypothesis dedup + lit-search action ────────────────────────


class TestTickGrounding:
    def test_near_duplicate_hypothesis_is_dropped(self, store: Any) -> None:
        qid = _mk_quest(store, "A quest")
        append_entry(
            store,
            qid,
            text="Published Winfree data will reveal a monotonic redundancy-yield curve",
            entry_type="hypothesis",
            by="agent",
        )
        before = len(store.chunks.list_chunks_for_ref(qid))
        payload = {
            "logbook": [
                {
                    "entry_type": "hypothesis",
                    "text": "Winfree published data reveals the monotonic redundancy yield curve",
                }
            ],
            "dossier_markdown": "",
        }
        out = run_quest_tick(store, qid, dispatch_fn=_fake_dispatch(payload))
        assert out.hypotheses_deduped == 1
        # +1, not +0: a successful tick always writes one chars-metered `cost`
        # deed now (gripe 162594), independent of whether the duplicate
        # hypothesis itself was dropped.
        assert len(store.chunks.list_chunks_for_ref(qid)) == before + 1

    def test_distinct_hypothesis_is_kept(self, store: Any) -> None:
        qid = _mk_quest(store, "A quest")
        append_entry(
            store,
            qid,
            text="Redundant binding raises yield",
            entry_type="hypothesis",
            by="agent",
        )
        payload = {
            "logbook": [
                {
                    "entry_type": "hypothesis",
                    "text": "Cooling rate controls defect density in tiles",
                }
            ],
            "dossier_markdown": "",
        }
        out = run_quest_tick(store, qid, dispatch_fn=_fake_dispatch(payload))
        assert out.hypotheses_deduped == 0
        assert out.logbook_added >= 1

    def test_planned_search_with_lit_lane_off_is_reported_not_dropped(
        self, store: Any
    ) -> None:
        # gr476100: the inquiry tick narrated a search dispatch but the
        # lane-off stage silently skipped it. A planned search that does not
        # run must show up on the outcome and in the logbook — gated on
        # meta.lit_lane since gr500282, not the compute lane.
        qid = _mk_quest(store, "A lit-dark quest")
        store.stamp_ref_meta(qid, {"lit_lane": "off"})
        payload = {"logbook": [], "searches": ["a", {"query": "b"}]}
        out = run_quest_tick(store, qid, dispatch_fn=_fake_dispatch(payload))
        assert out.searches_run == 0
        assert out.searches_refused == 2
        texts = [c.text for c in store.chunks.list_chunks_for_ref(qid)]
        assert any("2 planned search(es) NOT run" in t for t in texts)

    def test_compute_lane_off_still_runs_lit_search(self, store: Any) -> None:
        # gr500282: lit-search is network, not GPU compute — a lit-only quest
        # (meta.compute_lane='off', lit_lane unset) must still run its
        # searches; the compute lane no longer gates them.
        qid = _mk_quest(store, "A lit-only quest")
        store.stamp_ref_meta(qid, {"compute_lane": "off"})
        stand_in = _mk_quest(store, "A stand-in for a held paper")
        payload = {"logbook": [], "searches": ["co oxidation kinetics"]}

        def _search(
            _store: Any, _q: str, _exclude: list[int]
        ) -> list[tuple[int, float]]:
            return [(stand_in, 1.0)]

        out = run_quest_tick(
            store,
            qid,
            dispatch_fn=_fake_dispatch(payload),
            compute=False,
            search_fn=_search,
        )
        assert out.searches_run == 1
        assert out.searches_refused == 0
        assert out.papers_linked == 1

    def test_lit_lane_off_refusal_names_the_switch(self, store: Any) -> None:
        qid = _mk_quest(store, "A lit-dark quest")
        store.stamp_ref_meta(qid, {"lit_lane": "off"})
        payload = {"logbook": [], "searches": ["a"]}
        out = run_quest_tick(store, qid, dispatch_fn=_fake_dispatch(payload))
        assert out.searches_refused == 1
        texts = [c.text for c in store.chunks.list_chunks_for_ref(qid)]
        assert any("lit lane is off" in t and "lit_lane" in t for t in texts)
        assert any('"meta": {"lit_lane": "on"}' in t for t in texts)

    def test_unrun_searches_are_filed_on_one_open_todo(self, store: Any) -> None:
        # gr476100: a planned search that cannot run leaves a tracker with
        # the queries — one open todo per quest, a comment per later tick,
        # a fresh todo once the last is closed.
        from precis.quest.search import UNRUN_SEARCHES_KEY
        from precis.store.types import Tag

        def _todos() -> list[int]:
            with store.pool.connection() as conn:
                rows = conn.execute(
                    "SELECT ref_id FROM refs WHERE kind = 'todo' AND parent_id = %s "
                    "AND meta->>'content_key' = %s ORDER BY ref_id",
                    (qid, UNRUN_SEARCHES_KEY),
                ).fetchall()
            return [int(r[0]) for r in rows]

        qid = _mk_quest(store, "A lit-dark quest that wants papers")
        store.stamp_ref_meta(qid, {"lit_lane": "off"})
        payload = {
            "logbook": [],
            "searches": ["nasibulin cnt", {"query": "cnt review"}],
        }
        run_quest_tick(store, qid, dispatch_fn=_fake_dispatch(payload))
        [todo] = _todos()
        tags = {str(t) for t in store.tags_for(todo)}
        assert "STATUS:open" in tags
        body = " ".join(c.text for c in store.chunks.list_chunks_for_ref(todo))
        assert "nasibulin cnt" in body and "cnt review" in body
        assert "lit lane is off" in body
        quest_texts = [c.text for c in store.chunks.list_chunks_for_ref(qid)]
        assert any("NOT run" in t and "filed on" in t for t in quest_texts)

        payload2 = {"logbook": [], "searches": ["second query"]}
        run_quest_tick(store, qid, dispatch_fn=_fake_dispatch(payload2))
        assert _todos() == [todo]
        body = " ".join(c.text for c in store.chunks.list_chunks_for_ref(todo))
        assert "second query" in body

        store.add_tag(
            todo, Tag.closed("STATUS", "done"), set_by="system", replace_prefix=True
        )
        run_quest_tick(store, qid, dispatch_fn=_fake_dispatch(payload2))
        assert len(_todos()) == 2

    def test_unparseable_search_entry_is_reported(self, store: Any) -> None:
        qid = _mk_quest(store, "A quest with a malformed search")
        payload = {"logbook": [], "searches": ["real query", {"q": "wrong key"}, " "]}
        out = run_quest_tick(
            store,
            qid,
            dispatch_fn=_fake_dispatch(payload),
            compute=True,
            search_fn=lambda _s, _q, _e: [],
        )
        assert out.searches_run == 1
        assert out.searches_refused == 2

    def test_search_action_links_papers(self, store: Any) -> None:
        qid = _mk_quest(store, "A quest that needs grounding")
        stand_in = _mk_quest(store, "A stand-in for a held paper")  # any linkable ref
        payload = {
            "logbook": [],
            "searches": ["dna tile yield"],
            "dossier_markdown": "",
            "proposals": [],
        }

        def _search(
            _store: Any, _q: str, _exclude: list[int]
        ) -> list[tuple[int, float]]:
            return [(stand_in, 1.0)]

        out = run_quest_tick(
            store,
            qid,
            dispatch_fn=_fake_dispatch(payload),
            compute=True,
            search_fn=_search,
        )
        assert out.searches_run == 1
        assert out.papers_linked == 1
        served = {
            ln.src_ref_id
            for ln in store.links_for(qid, direction="in", relation="serves")
        }
        assert stand_in in served

    def test_search_action_accepts_hyde_dict_shape(
        self, store: Any, monkeypatch: Any
    ) -> None:
        # A `searches` entry may be a {"query": ..., "hypothetical": ...}
        # object (HyDE — dossier-hygiene design), not just the legacy plain
        # string — `run_quest_tick` must pass it through to
        # `run_search_step` raw, not `str()`-coerce it into gibberish.
        from precis.handlers._paper_search import FusedBlockSearch

        qid = _mk_quest(store, "A quest that needs HyDE grounding")
        hyde_hit = _mk_quest(store, "A stand-in for a HyDE-matched paper")

        monkeypatch.setattr(
            FusedBlockSearch,
            "run",
            lambda self, **kw: SimpleNamespace(
                hits=[(None, SimpleNamespace(id=hyde_hit), 1.0)]
            ),
        )

        payload = {
            "logbook": [],
            "searches": [
                {
                    "query": "rate limiting step",
                    "hypothetical": (
                        "The rate-limiting step is proton transfer to the "
                        "adsorbed oxygen."
                    ),
                }
            ],
            "dossier_markdown": "",
            "proposals": [],
        }

        out = run_quest_tick(
            store,
            qid,
            dispatch_fn=_fake_dispatch(payload),
            compute=True,
            search_fn=lambda *a, **kw: [],  # the S2+acquire leg finds nothing
        )
        assert out.searches_run == 1
        assert out.papers_linked == 1
        served = {
            ln.src_ref_id
            for ln in store.links_for(qid, direction="in", relation="serves")
        }
        assert hyde_hit in served
