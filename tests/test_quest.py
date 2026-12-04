"""Tests for the `quest` kind — the striving above the work (quest layer,
slice 1, ``quest-layer`` (git-only)).

Covers: create (emits the embeddable card + STATUS:active), the append-only
logbook (entry types + deed/tote accounting), the `serves` relation + its
read-time inverse, and the `view='tree'` rollup (servers grouped by kind,
sub-quest recursion, deed ledger). Runs against real PG (the ``store`` fixture)
so it exercises migration 0064's seeds + the tag-axis enforcement.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from precis.mcpd.verbcall import render_verb
from tests._autocatpath import needs_engine


def _handler(store: Any) -> Any:
    from precis.dispatch import Hub
    from precis.handlers.quest import QuestHandler

    return QuestHandler(hub=Hub(store=store))


def _created_id(resp: Any) -> int:
    m = re.search(r"\bqu(\d+)\b", resp.body)
    assert m is not None, f"no quest handle in ack: {resp.body!r}"
    return int(m.group(1))


def _stamp_entries(store: Any, qid: int, days_ago: list[float]) -> list[Any]:
    """Set each quest_log chunk's ``created_at`` to ``days_ago`` days in the
    past, oldest→newest in list order; return the applied datetimes."""
    from datetime import UTC, datetime, timedelta

    with store.pool.connection() as conn:
        ids = [
            r[0]
            for r in conn.execute(
                "SELECT chunk_id FROM chunks WHERE ref_id=%s "
                "AND chunk_kind='quest_log' ORDER BY chunk_id",
                (qid,),
            ).fetchall()
        ]
        now = datetime.now(UTC)
        times = [now - timedelta(days=d) for d in days_ago]
        for cid, ts in zip(ids, times):
            conn.execute("UPDATE chunks SET created_at=%s WHERE chunk_id=%s", (ts, cid))
        conn.commit()
    return times


class TestQuestCreate:
    def test_put_creates_striving_with_card_and_active_status(self, store: Any) -> None:
        h = _handler(store)
        resp = h.put(text="A NO→NH₃ catalyst with no external energy")
        qid = _created_id(resp)
        ref = store.get_ref(kind="quest", id=qid)
        assert ref.title.startswith("A NO→NH₃")
        # born striving
        tags = [str(t) for t in store.tags_for(qid)]
        assert "STATUS:active" in tags
        # embeddable card_combined emitted (ord=-1) = the quest vector
        with store.pool.connection() as conn:
            card = conn.execute(
                "select text from chunks where ref_id=%s and ord=-1", (qid,)
            ).fetchone()
        assert card is not None and "catalyst" in card[0]

    def test_lifecycle_status_is_accepted_but_done_is_not(self, store: Any) -> None:
        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="Heal the environment"))
        # dormant/abandoned are legal transitions
        h.tag(id=qid, add=["STATUS:dormant"])
        assert "STATUS:dormant" in [str(t) for t in store.tags_for(qid)]
        # a quest never completes — `done` is not on its axis
        try:
            h.tag(id=qid, add=["STATUS:done"])
        except BadInput:
            pass
        else:  # pragma: no cover - guard
            raise AssertionError("STATUS:done should be rejected on a quest")


class TestLogbook:
    def test_append_entry_and_render_ledger(self, store: Any) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="A solid NO→NH₃ catalyst"))
        h.put(id=qid, text="Try Fe–N₄ single-atom sites", entry="hypothesis")
        h.put(id=qid, text="Barrier too high on the second PCET", entry="dead-end")
        h.put(id=qid, text="Found a viable dual-metal site", entry="milestone")
        body = h.get(id=qid).body
        assert "logbook" in body
        assert "hypothesis" in body and "dead-end" in body and "milestone" in body
        # a milestone is a deed
        assert "1 deed" in body

    def test_default_render_shows_tail_only_full_logbook_behind_view(
        self, store: Any
    ) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst, tail-vs-full logbook"))
        for i in range(14):
            h.put(id=qid, text=f"entry number {i}", entry="note")
        body = h.get(id=qid).body
        assert "entry number 13" in body  # last entry — always in the tail
        assert "entry number 0" not in body  # first entry — truncated away
        assert "14 entries" in body  # total count still shown
        assert "view='logbook'" in body  # hint to the full notebook

        full = h.get(id=qid, view="logbook").body
        assert "entry number 0" in full
        assert "entry number 13" in full

    def test_logbook_entries_carry_utc_z_stamps(self, store: Any) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="Stamps on the lab notebook"))
        h.put(id=qid, text="stamped", entry="note")
        body = h.get(id=qid, view="logbook").body
        assert re.search(r"### note · \d{4}-\d{2}-\d{2} \d{2}:\d{2}Z", body)

    def test_logbook_since_limits_the_window(self, store: Any) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="A windowed lab notebook"))
        for i in range(6):
            h.put(id=qid, text=f"entry number {i}", entry="note")
        times = _stamp_entries(store, qid, [10, 8, 6, 4, 2, 1])

        # relative bound: '7d' keeps only the four newest entries
        body = h.get(id=qid, view="logbook", args={"since": "7d"}).body
        for i in (2, 3, 4, 5):
            assert f"entry number {i}" in body
        assert "entry number 0" not in body and "entry number 1" not in body
        assert "window:" in body and "since" in body
        assert "next:" not in body  # whole window fits the default page

        # ISO bound, inclusive low end — entry 4's own stamp
        since_iso = times[4].isoformat().replace("+00:00", "Z")
        body = h.get(id=qid, view="logbook", args={"since": since_iso}).body
        assert "entry number 5" in body and "entry number 4" in body
        assert "entry number 3" not in body
        assert f"since {since_iso}" in body

    def test_logbook_until_is_exclusive(self, store: Any) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="An until-windowed lab notebook"))
        for i in range(5):
            h.put(id=qid, text=f"entry number {i}", entry="note")
        times = _stamp_entries(store, qid, [5, 4, 3, 2, 1])
        until = times[3].isoformat().replace("+00:00", "Z")
        body = h.get(id=qid, view="logbook", args={"until": until}).body
        for i in (0, 1, 2):
            assert f"entry number {i}" in body
        assert "entry number 3" not in body and "entry number 4" not in body

    def test_logbook_limit_pages_the_older_window(self, store: Any) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="A paged lab notebook"))
        for i in range(6):
            h.put(id=qid, text=f"entry number {i}", entry="note")
        _stamp_entries(store, qid, [10, 8, 6, 4, 2, 1])

        page1 = h.get(id=qid, view="logbook", args={"limit": 2}).body
        assert "newest 2 of 6 entries" in page1
        assert "entry number 5" in page1 and "entry number 4" in page1
        assert "entry number 3" not in page1
        # the trailer names the older page — an until= call, never page=
        m = re.search(r"next: get (\{[^}]*\}) — 4 older entries", page1)
        assert m is not None, page1
        assert "page=" not in page1
        nxt = json.loads(m.group(1))
        assert nxt["path"] == "quest/get" and nxt["view"] == "logbook"
        assert isinstance(nxt.get("until"), str) and nxt["limit"] == 2

        page2 = h.get(
            id=qid,
            view="logbook",
            args={"until": nxt["until"], "limit": 2},
        ).body
        assert "entry number 3" in page2 and "entry number 2" in page2
        assert "entry number 5" not in page2 and "entry number 4" not in page2

    def test_logbook_bad_window_args_rejected(self, store: Any) -> None:
        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="Bad window args"))
        h.put(id=qid, text="x", entry="note")
        for bad in (
            {"since": "last weekish"},
            {"until": "eventually"},
            {"limit": 0},
            {"limit": -3},
            {"limit": "two"},
        ):
            try:
                h.get(id=qid, view="logbook", args=bad)
            except BadInput:
                pass
            else:  # pragma: no cover - guard
                raise AssertionError(f"args={bad} should be rejected")

    def test_cost_entries_sum_into_the_tote(self, store: Any) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="Bio/o-chem NO→NH₃ route"))
        h.put(id=qid, text="relax batch A", entry="result", cost=1.5)
        h.put(id=qid, text="relax batch B", entry="result", cost=2.0)
        body = h.get(id=qid, view="tree").body
        assert "tote 3.5" in body

    def test_bad_entry_type_rejected(self, store: Any) -> None:
        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="Some striving"))
        try:
            h.put(id=qid, text="x", entry="not-a-type")
        except BadInput as e:
            assert "milestone" in str(e.next)
        else:  # pragma: no cover - guard
            raise AssertionError("unknown entry type should be rejected")

    def test_append_rejects_tags(self, store: Any) -> None:
        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="Some striving"))
        try:
            h.put(id=qid, text="entry", tags=["x"])
        except BadInput:
            pass
        else:  # pragma: no cover - guard
            raise AssertionError("append should reject tags=")

    def test_append_with_link_does_both(self, store: Any) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="Some striving"))
        other = _created_id(h.put(text="Another striving"))
        resp = h.put(id=qid, text="entry", link=f"quest:{other}", rel="serves")
        assert "logged" in resp.body and "linked" in resp.body
        assert "entry" in h.get(id=qid, view="tree").body
        assert any(
            link.dst_ref_id == other for link in h.store.links_for(qid, direction="out")
        )

    def test_append_ack_prints_the_linkable_handle(self, store: Any) -> None:
        """gr511468: the ack used to print ``(entry N)`` — 1-based, while
        ``qu<id>~N`` selects a chunk by its 0-based ord, so a link built
        from the ack missed by one (or hit the previous entry). The ack
        now prints the linkable handle itself."""
        from precis.utils.link_target import parse_link_target

        h = _handler(store)
        qid = _created_id(h.put(text="Some striving"))
        first = h.put(id=qid, text="first", entry="note")
        second = h.put(id=qid, text="second", entry="result")
        assert f"(qu{qid}~0)" in first.body
        assert f"(qu{qid}~1)" in second.body
        # the printed handle resolves to the entry just written
        target = parse_link_target(f"quest:qu{qid}~1", store=store)
        assert target.pos == 1
        block = store.chunks.get_chunk(qid, pos=target.pos)
        assert block is not None and block.text == "second"


class TestEdit:
    def test_edit_replace_rewrites_founding_text_keeps_logbook_and_links(
        self, store: Any
    ) -> None:
        """gripe 169979: edit(mode='replace') rewrites the founding striving
        statement in place — without touching logbook entries or
        serves/served-by links."""
        from tests.workers._helpers import seed_ref

        h = _handler(store)
        qid = _created_id(h.put(text="A NO->NH3 catalyst, first draft wording"))
        h.put(id=qid, text="Try Fe-N4 single-atom sites", entry="hypothesis")
        proj = seed_ref(store, title="Screen Fe-N4 candidates")
        store.add_link(src_ref_id=proj, dst_ref_id=qid, relation="serves")

        resp = h.edit(id=qid, mode="replace", text="A NO->NH3 catalyst, polished")
        assert "replaced" in resp.body

        ref = store.get_ref(kind="quest", id=qid)
        assert ref.title.startswith("A NO->NH3 catalyst, polished")
        assert "first draft wording" not in ref.title

        # logbook entry survives untouched
        body = h.get(id=qid).body
        assert "hypothesis" in body
        assert "Try Fe-N4 single-atom sites" in body

        # serves link survives untouched
        served = store.links_for(qid, direction="in", relation="serves")
        assert any(ln.src_ref_id == proj for ln in served)

        # the rewritten statement re-embeds into the card_combined chunk
        with store.pool.connection() as conn:
            card = conn.execute(
                "select text from chunks where ref_id=%s and ord=-1", (qid,)
            ).fetchone()
        assert card is not None and "polished" in card[0]

    def test_edit_requires_replace_mode_and_text(self, store: Any) -> None:
        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="Some striving"))
        try:
            h.edit(id=qid, mode="append", text="x")
        except BadInput:
            pass
        else:  # pragma: no cover - guard
            raise AssertionError("edit should reject mode!='replace'")
        try:
            h.edit(id=qid, mode="replace")
        except BadInput:
            pass
        else:  # pragma: no cover - guard
            raise AssertionError(
                'create {"path": "quest/edit", "mode": "replace"} should require text='
            )

    # ── meta.demand / meta.supply (roadmap capability axes) ──────────

    def test_edit_meta_demand_and_supply_accepted(self, store: Any) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="Capability: positional accuracy"))
        demand = {
            "positional_accuracy_nm": {
                "value": 2.0,
                "source": "se:hexfold-valve",
                "reason": "port pitch tolerance",
            }
        }
        supply = {"positional_accuracy_nm": {"value": 6.0, "evidence": ["fi42"]}}
        resp = h.edit(id=qid, meta={"demand": demand, "supply": supply})
        assert "patched meta" in resp.body
        ref = store.get_ref(kind="quest", id=qid)
        assert ref.meta["demand"] == demand
        assert ref.meta["supply"] == supply

    def test_edit_meta_supply_empty_evidence_refused(self, store: Any) -> None:
        """Acceptance criterion 4: a supply number with no citation is
        refused with a message naming the rule."""
        import pytest

        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="Capability"))
        with pytest.raises(BadInput, match="no number, no rung"):
            h.edit(id=qid, meta={"supply": {"k": {"value": 1.0, "evidence": []}}})
        assert "supply" not in (store.get_ref(kind="quest", id=qid).meta or {})

    def test_edit_meta_supply_prose_evidence_refused(self, store: Any) -> None:
        """Evidence must be a HANDLE, not any non-empty string — otherwise
        ``evidence=['trust me']`` passes the citation gate while citing
        nothing, and the rule is decorative."""
        import pytest

        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="Capability"))
        with pytest.raises(BadInput, match="must be handles"):
            h.edit(
                id=qid, meta={"supply": {"k": {"value": 1.0, "evidence": ["trust me"]}}}
            )
        assert "supply" not in (store.get_ref(kind="quest", id=qid).meta or {})

    def test_edit_meta_supply_missing_evidence_key_refused(self, store: Any) -> None:
        import pytest

        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="Capability"))
        with pytest.raises(BadInput, match="no number, no rung"):
            h.edit(id=qid, meta={"supply": {"k": {"value": 1}}})

    def test_edit_meta_demand_requires_source_and_number(self, store: Any) -> None:
        import pytest

        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="Capability"))
        with pytest.raises(BadInput, match="source must be a non-empty string"):
            h.edit(id=qid, meta={"demand": {"k": {"value": 1.0, "reason": "r"}}})
        with pytest.raises(BadInput, match="value must be a number"):
            h.edit(
                id=qid,
                meta={
                    "demand": {"k": {"value": "two", "source": "qu1", "reason": "r"}}
                },
            )

    # ── meta.fidelity_* holds (gr537835) ───────────────────────────

    def test_edit_meta_fidelity_hold_stored_and_logged(self, store: Any) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst"))
        resp = h.edit(
            id=qid, meta={"fidelity_restale_cap": 0, "fidelity_promote_neb": 3}
        )
        assert "patched meta" in resp.body
        meta = store.get_ref(kind="quest", id=qid).meta
        assert meta["fidelity_restale_cap"] == 0
        assert meta["fidelity_promote_neb"] == 3
        events = [e for e in store.events_for(qid) if e.event == "meta_patched"]
        assert events[0].payload["new"]["fidelity_restale_cap"] == 0

    def test_edit_meta_fidelity_bad_values_refused(self, store: Any) -> None:
        import pytest

        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst"))
        for key in (
            "fidelity_restale_cap",
            "fidelity_restale_band",
            "fidelity_promote_neb",
            "fidelity_promote_verify",
        ):
            for bad in (-1, "x", True, 1.5):
                with pytest.raises(BadInput):
                    h.edit(id=qid, meta={key: bad})
        assert "fidelity_restale_cap" not in store.get_ref(kind="quest", id=qid).meta

    def test_get_view_meta_lists_patchable_keys(self, store: Any) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst"))
        assert "(none set)" in h.get(id=qid, view="meta").body
        h.edit(id=qid, meta={"fidelity_restale_cap": 0, "compute_lane": "off"})
        body = h.get(id=qid, view="meta").body
        assert "fidelity_restale_cap: 0" in body
        assert 'compute_lane: "off"' in body

    # ── meta.reaction_config (gr489168) ────────────────────────────

    def test_edit_meta_reaction_config_shallow_merges_and_logs(
        self, store: Any
    ) -> None:
        """gr489168: a ``reaction_config`` patch shallow-merges into the
        stored config — flipping ``network_her`` keeps ``slab``/``mlip``/
        ``search`` — and the write lands a ``meta_patched`` ref_events row."""
        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst"))
        store.stamp_ref_meta(
            qid,
            {
                "reaction_config": {
                    "name": "no_to_nh3_pd",
                    "substrate": "NO",
                    "target": "NH3",
                    "network": "ammonia",
                    "slab": {"element": "Pd", "size": [3, 3, 4]},
                    "mlip": {"backend": "mace"},
                    "search": {"seeds": [0, 1]},
                }
            },
        )

        resp = h.edit(id=qid, meta={"reaction_config": {"network_her": True}})
        assert "patched meta" in resp.body
        rc = store.get_ref(kind="quest", id=qid).meta["reaction_config"]
        assert rc["network_her"] is True
        assert rc["slab"] == {"element": "Pd", "size": [3, 3, 4]}
        assert rc["mlip"] == {"backend": "mace"}
        assert rc["search"] == {"seeds": [0, 1]}

        events = [e for e in store.events_for(qid) if e.event == "meta_patched"]
        assert events
        assert events[0].payload["new"]["reaction_config"]["network_her"] is True
        assert "network_her" not in (
            events[0].payload["old"].get("reaction_config") or {}
        )

    def test_edit_meta_reaction_config_non_dict_refused(self, store: Any) -> None:
        import pytest

        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst"))
        with pytest.raises(BadInput, match="must be a dict"):
            h.edit(id=qid, meta={"reaction_config": "ammonia"})

    def test_edit_meta_reaction_config_unknown_key_refused(self, store: Any) -> None:
        import pytest

        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst"))
        with pytest.raises(BadInput, match="not autocatpath Config fields"):
            h.edit(id=qid, meta={"reaction_config": {"her": True}})
        assert "reaction_config" not in (store.get_ref(kind="quest", id=qid).meta or {})

    def test_edit_meta_reaction_config_network_her_must_be_bool(
        self, store: Any
    ) -> None:
        import pytest

        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst"))
        with pytest.raises(BadInput, match="network_her must be a bool"):
            h.edit(id=qid, meta={"reaction_config": {"network_her": "yes"}})


def test_reaction_config_allowlist_pinned_to_engine_fields() -> None:
    """``_REACTION_CONFIG_KEYS`` is the fallback the handler validates
    ``meta.reaction_config`` against when the ``catalyst`` extra isn't
    installed — it must equal the autocatpath ``Config`` dataclass's own
    field names, or a new engine knob silently refuses (or a removed one
    silently accepts)."""
    import dataclasses

    autocatpath_config = needs_engine("autocatpath.config")
    from precis.handlers.quest import _REACTION_CONFIG_KEYS

    engine = {f.name for f in dataclasses.fields(autocatpath_config.Config)}
    assert set(_REACTION_CONFIG_KEYS) == engine


class TestServesAndTree:
    def test_serves_edge_surfaces_in_tree(self, store: Any) -> None:
        from tests.workers._helpers import seed_ref

        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst"))
        # a paper (plain ref) put in the quest's service
        proj = seed_ref(store, title="Screen Fe–N₄ candidates")
        store.add_link(src_ref_id=proj, dst_ref_id=qid, relation="serves")

        tree = h.get(id=qid, view="tree").body
        assert "paper (1) serving" in tree
        assert "Screen Fe–N₄" in tree
        # inverse resolves: the quest is served-by the project
        served = store.links_for(qid, direction="out", relation="served-by")
        assert any(proj in (ln.src_ref_id, ln.dst_ref_id) for ln in served)

    def test_draft_links_serves_via_public_link_path(self, store: Any) -> None:
        """gripe 161912: a draft can be wired as a quest's server through
        the public ``link()`` verb (not a direct store INSERT), and the
        tree rollup — which walks ``links_for(direction='in',
        relation='serves')`` — sees it."""
        from precis.dispatch import Hub
        from precis.handlers.draft import DraftHandler

        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst"))

        proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
        draft = DraftHandler(hub=Hub(store=store))
        draft.put(id="serving-doc", title="Serving Doc", project=proj)

        resp = draft.link(id="serving-doc", target=f"quest:{qid}", rel="serves")
        assert "link" in resp.body

        tree = h.get(id=qid, view="tree").body
        assert "draft (1) serving" in tree
        assert "Serving Doc" in tree

    def test_served_by_from_quest_side_stores_serves_server_to_quest(
        self, store: Any
    ) -> None:
        """``rel='served-by'`` from the quest is stored as ``serves`` from
        the server (one canonical row), shows in the tree, removes with the
        same spelling, and is cycle-checked like the ``serves`` form."""
        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst"))
        sub = _created_id(h.put(text="A sub-quest"))
        todo = store.insert_ref(kind="todo", slug=None, title="Serving Todo").id

        ack = h.link(id=qid, target=f"todo:{todo}", rel="served-by")
        assert "serves" in ack.body

        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT src_ref_id, dst_ref_id, relation FROM links "
                "WHERE %s IN (src_ref_id, dst_ref_id)",
                (todo,),
            ).fetchall()
        assert rows == [(todo, qid, "serves")]

        tree = h.get(id=qid, view="tree").body
        assert "Serving Todo" in tree
        assert tree.count("A NO→NH₃ catalyst") == 1

        # the server-side spelling is the identical row (idempotent)
        h.link(id=qid, target=f"todo:{todo}", rel="served-by")
        assert len(store.links_for(qid, direction="in", relation="serves")) == 1

        rm = h.link(id=qid, target=f"todo:{todo}", rel="served-by", mode="remove")
        assert "1 edge removed" in rm.body
        assert store.links_for(qid, direction="in", relation="serves") == []

        # sub serves qid; qid served-by sub would close a cycle -> refused
        store.add_link(src_ref_id=sub, dst_ref_id=qid, relation="serves")
        with pytest.raises(BadInput, match="cycle"):
            h.link(id=sub, target=f"quest:{qid}", rel="served-by")

    def test_tree_caps_servers_per_kind_and_points_at_links(self, store: Any) -> None:
        """2026-10-01: the roadmap root's tree listed 84 papers under one
        sub-quest and the response frame cut the capability ledger off the
        end. The tree is a rollup — eight per kind, then a pointer."""
        from tests.workers._helpers import seed_ref

        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst"))
        for i in range(11):
            pid = seed_ref(store, title=f"Serving paper {i:02d}")
            store.add_link(src_ref_id=pid, dst_ref_id=qid, relation="serves")

        tree = h.get(id=qid, view="tree").body
        assert "paper (11) serving" in tree
        assert tree.count("▸ ") == 8
        assert (
            f"… +3 more — {render_verb('get', 'quest', id=qid, view='links')}" in tree
        )
        assert h.get(id=qid, view="links").body.count("(serves)") == 11

    def test_sub_quest_recurses_under_grand_quest(self, store: Any) -> None:
        h = _handler(store)
        grand = _created_id(h.put(text="Heal the environment"))
        sub = _created_id(h.put(text="A NO→NH₃ catalyst"))
        # sub-quest serves the grand striving (a DAG of strivings)
        store.add_link(src_ref_id=sub, dst_ref_id=grand, relation="serves")

        tree = h.get(id=grand, view="tree").body
        # the grand quest renders, and the sub-quest nests beneath it
        assert "Heal the environment" in tree
        assert "A NO→NH₃ catalyst" in tree
        # sub-quest is not miscounted as an ordinary 'quest' server group
        assert "quest (1) serving" not in tree


class TestCreateAckHintsRoundTrip:
    def test_create_ack_hints_parse_and_get_hint_executes(self, store: Any) -> None:
        """The ``link(...)`` hint used to be ``target='quest'+':123'``
        — a BinOp the literals-only command parser rejects. It's now
        the universal handle form (like
        ``_render_tree`` already used), and the unknowable todo id is a
        quoted ``<todo-id>`` template rather than a bareword ``id=N``."""
        from tests.hintcheck import assert_hints_round_trip

        h = _handler(store)
        resp = h.put(text="A hint round-trip striving")
        qid = _created_id(resp)

        def dispatch(verb: str, kwargs: dict[str, Any]) -> Any:
            kwargs = dict(kwargs)
            kwargs.pop("kind", None)
            return getattr(h, verb)(**kwargs)

        hints = assert_hints_round_trip(resp.body, dispatch, whole_body=True)
        link_hints = [hh for hh in hints if '"path": "todo/link"' in hh]
        assert link_hints, (
            f'expected a create {{"path": "todo/link"}} hint in the create ack: {hints!r}'
        )
        assert f'"target": "qu{qid}"' in link_hints[0]
        assert "<todo-id>" in link_hints[0]


class TestTreeNextBlock:
    def test_no_servers_renders_intact_next_block(self, store: Any) -> None:
        """Regression: ``lines += render_next_section(...)`` iterated the
        returned str character-by-character (list += str appends one
        element per char), exploding the breadcrumb into one char per
        line. The tree render for a quest with no linked servers must
        keep the "Next:" hint as real lines, not shredded characters."""
        h = _handler(store)
        qid = _created_id(h.put(text="A lone striving with no servers yet"))
        tree = h.get(id=qid, view="tree").body

        assert "Next:" in tree
        # The literal call text survives as one contiguous line, not
        # scattered one character per line.
        assert "put a project/goal in this quest's service" in tree
        assert "record a logbook entry" in tree
        lines = tree.split("\n")
        # A char-by-char explosion would produce dozens of single/blank
        # lines; sanity-cap total line count for a tiny quest body.
        assert len(lines) < 40, f"suspiciously many lines ({len(lines)}): {lines!r}"
        # No line should be a single stray character (the char-by-char
        # failure mode), aside from legitimate short glyphs.
        assert not any(len(ln) == 1 and ln not in ("", "…") for ln in lines)

    def test_no_servers_link_hint_is_a_quoted_template(self, store: Any) -> None:
        """No todo exists yet at this call site, so the id genuinely
        can't be interpolated — it must still be a quoted, parseable
        placeholder (``id='<todo-id>'``), not the bareword
        ``id=N`` that used to raise ``CommandParseError`` on copy-paste."""
        from tests.hintcheck import assert_hints_round_trip

        h = _handler(store)
        qid = _created_id(h.put(text="Another lone striving"))
        tree = h.get(id=qid, view="tree").body

        def dispatch(verb: str, kwargs: dict[str, Any]) -> Any:
            kwargs = dict(kwargs)
            kwargs.pop("kind", None)
            return getattr(h, verb)(**kwargs)

        hints = assert_hints_round_trip(tree, dispatch)
        link_hints = [hh for hh in hints if '"path": "todo/link"' in hh]
        assert link_hints, f'expected a create {{"path": "todo/link"}} hint: {hints!r}'
        assert '"id": "<todo-id>"' in link_hints[0]


class TestListViews:
    def test_active_list_view(self, store: Any) -> None:
        h = _handler(store)
        _created_id(h.put(text="Striving one"))
        body = h.get(id="/active").body
        assert "Striving one" in body


class TestStatusAndRubricViews:
    """gr489411 — view='status' / view='rubric' are the names callers
    reach for; serve them instead of erroring."""

    def test_status_view(self, store: Any) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst"))
        body = h.get(id=qid, view="status").body
        assert "striving active" in body

    def test_status_view_reports_loop_armed(self, store: Any) -> None:
        """td767061 — status says whether the tick loop is armed."""
        from precis.workers.service_config import set_service_prio

        h = _handler(store)
        qid = _created_id(h.put(text="A looping striving"))
        # No STATUS tag: the reconciler mints nothing for it.
        h.tag(id=qid, remove=["STATUS:active"])
        assert "no loop is minted" in h.get(id=qid, view="status").body
        h.tag(id=qid, add=["STATUS:active"])
        body = h.get(id=qid, view="status").body
        assert "loop: dark" in body
        assert "no loop is minted" not in body
        set_service_prio(store, "h1", "quest_loop_reconcile", 1)
        assert "loop: lit" in h.get(id=qid, view="status").body
        set_service_prio(store, "h1", "quest_loop_reconcile", 0)
        assert "loop: off" in h.get(id=qid, view="status").body
        h.tag(id=qid, add=["STATUS:dormant"])
        assert "no loop is minted" in h.get(id=qid, view="status").body

    def test_status_view_dormant(self, store: Any) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="A dormant striving"))
        h.tag(id=qid, add=["STATUS:dormant"])
        body = h.get(id=qid, view="status").body
        assert "striving dormant" in body

    def test_prio_renders_the_ladder_name(self, store: Any) -> None:
        """gr592664: the read spells the same axis the write took — the
        stored number with its ladder name (``priority: 3 (high)``);
        off-ladder numbers (2) have no name and render bare."""
        h = _handler(store)
        qid = _created_id(h.put(text="A striving", prio=3))
        assert "priority: 3 (high)" in h.get(id=qid, view="status").body
        # the default digest header and the tree rollup spell it the same
        assert "priority: 3 (high)" in h.get(id=qid).body
        assert "prio=3 (high)" in h.get(id=qid, view="tree").body

        qid2 = _created_id(h.put(text="A mid striving", prio=2))
        body = h.get(id=qid2, view="status").body
        assert "priority: 2" in body
        assert "priority: 2 (" not in body

        # A bare prio-write receipt names it too.
        resp = h.tag(id=qid2, prio=1)
        assert "prio=1 (urgent)" in resp.body

    def test_status_view_fresh_quest_degrades(self, store: Any) -> None:
        """gr592666 — a fresh quest reports every section empty rather
        than raising."""
        h = _handler(store)
        qid = _created_id(h.put(text="A lone striving"))
        body = h.get(id=qid, view="status").body
        assert "momentum:" in body
        assert "candidates: none yet" in body
        assert "gaps (1):" in body and "thin-support" in body
        assert "last tick: never" in body
        assert "holds:" not in body

    def test_status_view_carries_frontier_counts(self, store: Any) -> None:
        """gr592666 — bands, trusted-per-axis counts and frontier handles,
        the orientation data that used to need frontier+gaps+results."""
        from precis.quest import compute as compute_mod

        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst"))
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        cell = {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]}
        sid = compute_mod.ensure_candidate(
            store,
            qid,
            {
                "name": "Fe",
                "structure": {
                    "cell": cell,
                    "ops": [{"op": "add_atom", "element": "Fe", "frac": [0, 0, 0.5]}],
                },
            },
        )
        assert sid is not None
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=1,
            max_disp=0.0,
            energy=-9.5,
        )
        store.stamp_ref_meta(sid, {"barrier": 0.4, "barrier_trusted": True})
        sid2 = compute_mod.ensure_candidate(
            store,
            qid,
            {
                "name": "Co",
                "structure": {
                    "cell": cell,
                    "ops": [{"op": "add_atom", "element": "Co", "frac": [0, 0, 0.5]}],
                },
            },
        )
        assert sid2 is not None

        body = h.get(id=qid, view="status").body
        assert "objective: barrier (min)" in body
        assert "1 frontier" in body
        assert "1 awaiting" in body
        # trusted-per-axis coverage: Fe's converged relax + trusted barrier
        assert "barrier 1" in body
        assert "energy 1" in body
        assert f"st{sid} Fe" in body
        assert "no-literature" in body

    def _mint_quest_tick_job(self, store: Any, qid: int) -> Any:
        """A queued ``quest_tick`` coordinator job for ``qid`` — minted,
        never claimed (no ``job_event`` chunks: zero tick activity)."""
        todo = store.insert_ref(kind="todo", slug=None, title="drive the quest")
        return store.insert_ref(
            kind="job",
            slug=None,
            title="quest_tick",
            meta={"job_type": "quest_tick", "params": {"quest_id": qid}},
            parent_id=todo.id,
        )

    def test_status_view_names_last_tick(self, store: Any) -> None:
        """gr592666 — 'last tick' is actual tick activity: the newest
        ``job_event`` chunk on the quest's ``quest_tick`` job (the trail
        quest.status reads), not the job's mint time (td594198)."""
        from precis.workers.executors._common import append_chunk

        h = _handler(store)
        qid = _created_id(h.put(text="A ticked striving"))
        job = self._mint_quest_tick_job(store, qid)
        append_chunk(store, job.id, "job_event", "tick #1: 2 proposals")
        body = h.get(id=qid, view="status").body
        assert re.search(r"last tick: \d{4}-\d{2}-\d{2} \d{2}:\d{2}Z", body)

    def test_status_view_queued_unrun_job_reports_never(self, store: Any) -> None:
        """td594198 — a minted-but-never-claimed ``quest_tick`` job has no
        tick activity: its mint time is not a tick."""
        h = _handler(store)
        qid = _created_id(h.put(text="A queued striving"))
        self._mint_quest_tick_job(store, qid)
        body = h.get(id=qid, view="status").body
        assert "last tick: never" in body

    def test_status_view_last_tick_is_latest_tick_activity(self, store: Any) -> None:
        """td594198 — one coordinator job executes many ticks: 'last tick'
        is the newest ``job_event`` chunk, and a queued re-mint can't mask
        the previous loop's activity."""
        from datetime import UTC, datetime, timedelta

        from precis.workers.executors._common import append_chunk

        h = _handler(store)
        qid = _created_id(h.put(text="A long-running striving"))
        job = self._mint_quest_tick_job(store, qid)
        append_chunk(store, job.id, "job_event", "tick #1: 2 proposals")
        append_chunk(store, job.id, "job_event", "tick #2: 1 proposal")
        # Re-minted after a rest: queued, never claimed — contributes no
        # tick activity of its own.
        fresh = self._mint_quest_tick_job(store, qid)
        now = datetime.now(UTC)
        minted = now - timedelta(days=2)
        first, second = now - timedelta(hours=5), now - timedelta(hours=1)
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET created_at=%s WHERE ref_id=%s",
                (minted, job.id),
            )
            conn.execute(
                "UPDATE chunks SET created_at=%s WHERE ref_id=%s AND ord=0",
                (first, job.id),
            )
            conn.execute(
                "UPDATE chunks SET created_at=%s WHERE ref_id=%s AND ord=1",
                (second, job.id),
            )
            conn.execute(
                "UPDATE refs SET created_at=%s WHERE ref_id=%s",
                (now - timedelta(minutes=10), fresh.id),
            )
            conn.commit()
        body = h.get(id=qid, view="status").body
        assert f"last tick: {second.strftime('%Y-%m-%d %H:%MZ')}" in body
        assert minted.strftime("%Y-%m-%d %H:%MZ") not in body

    def test_status_view_trusted_covers_unevaluated_and_zero_axes(
        self, store: Any
    ) -> None:
        """td594198 — trusted-per-axis counts include a truly-unevaluated
        candidate's trusted measures (``unevaluated`` means missing a
        required objective value, not unmeasured) and declared axes with
        zero coverage, matching the web picker's counts."""
        from precis.quest import compute as compute_mod

        h = _handler(store)
        qid = _created_id(h.put(text="A NO→NH₃ catalyst"))
        store.stamp_ref_meta(
            qid,
            {
                "rubric_objectives": [
                    {"key": "barrier", "sense": "min"},
                    {"key": "selectivity_margin", "sense": "min"},
                ]
            },
        )
        cell = {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]}
        sid = compute_mod.ensure_candidate(
            store,
            qid,
            {
                "name": "Fe",
                "structure": {
                    "cell": cell,
                    "ops": [{"op": "add_atom", "element": "Fe", "frac": [0, 0, 0.5]}],
                },
            },
        )
        assert sid is not None
        # Converged relax but no barrier sim: no declared-objective value,
        # so Fe lands in `unevaluated` — yet its `energy` measure IS
        # trusted coverage.
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=1,
            max_disp=0.0,
            energy=-9.5,
        )
        body = h.get(id=qid, view="status").body
        assert "1 awaiting" in body
        assert "energy 1" in body
        assert "barrier 0" in body
        assert "selectivity_margin 0" in body

    def test_status_view_lists_holds_in_force(self, store: Any) -> None:
        """gr592666 — operator holds surface so an agent doesn't re-dispatch
        into them."""
        h = _handler(store)
        qid = _created_id(h.put(text="A held striving"))
        store.stamp_ref_meta(
            qid,
            {
                "fidelity_restale_cap": 0,
                "fidelity_promote_neb": 0,
                "compute_lane": "off",
            },
        )
        body = h.get(id=qid, view="status").body
        assert "holds:" in body
        assert "fidelity_restale_cap=0" in body
        assert "fidelity_promote_neb=0" in body
        assert "compute_lane=off" in body

    def test_status_view_inquiry_body_has_no_frontier_block(self, store: Any) -> None:
        """An inquiry-body quest has no Pareto frontier at all (the frontier
        view says so plainly) — status says it in one line."""
        h = _handler(store)
        qid = _created_id(h.put(text="An inquiry striving"))
        store.stamp_ref_meta(qid, {"quest_body": "inquiry"})
        body = h.get(id=qid, view="status").body
        assert "inquiry body: no Pareto frontier" in body
        assert "trusted:" not in body

    def test_rubric_view_empty(self, store: Any) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="An unrubriced striving"))
        body = h.get(id=qid, view="rubric").body
        assert "no rubric" in body

    def test_rubric_view_lists_axes(self, store: Any) -> None:
        h = _handler(store)
        qid = _created_id(h.put(text="A rubriced striving"))
        h.edit(
            id=qid,
            meta={
                "rubric_objectives": [
                    {"key": "faradaic_efficiency", "sense": "max"},
                    {"key": "span_at_Uopt", "sense": "min", "optional": True},
                ]
            },
        )
        body = h.get(id=qid, view="rubric").body
        assert "faradaic_efficiency max" in body
        assert "span_at_Uopt min (optional)" in body


class TestTickDryrun:
    def test_tick_dryrun_refuses_budget_below_minimum(self, store: Any) -> None:
        from precis.errors import BadInput

        h = _handler(store)
        qid = _created_id(h.put(text="A budgeted dry run"))
        with pytest.raises(BadInput, match="at least 23"):
            h.get(id=qid, view="tick-dryrun", args={"budget": 22})

    @pytest.mark.parametrize("budget", [23, 40])
    def test_tick_dryrun_caps_whole_preview(
        self, store: Any, monkeypatch: pytest.MonkeyPatch, budget: int
    ) -> None:
        from precis.quest import tick

        h = _handler(store)
        qid = _created_id(h.put(text="A budgeted dry run"))
        monkeypatch.setattr(tick, "build_tick_prompt", lambda *a, **kw: "α" * 100)

        body = h.get(id=qid, view="tick-dryrun", args={"budget": budget}).body
        assert len(body.encode("utf-8")) <= budget * 4
        assert body.startswith("dry run: no model called, nothing written\n")
        assert '(preview truncated; increase "budget": "<N>")' in body
        assert ("α" in body) == (budget > 23)

    @pytest.mark.parametrize("legacy_ledger", [False, True])
    def test_tick_dryrun_returns_prompt_without_writes(
        self, store: Any, monkeypatch: pytest.MonkeyPatch, legacy_ledger: bool
    ) -> None:
        """Preview missing or legacy dossier state without changing stored data."""
        from unittest.mock import Mock

        import numpy as np

        from precis.errors import NotFound
        from precis.quest.dossier import dossier_ref_id, ensure_ledger_chunk
        from precis.skill_index import injection
        from precis.structure import canonical
        from precis.structure.cell import Cell
        from precis.structure.scene import Atom, Scene
        from precis.utils.llm import autoskill
        from precis.utils.llm.router import DispatchClient

        h = _handler(store)
        qid = _created_id(h.put(text="A dry-run striving"))
        h.put(id=qid, text="first notebook line", entry="note")
        legacy_text = "## Open\n- Check the legacy candidate again\n"
        if legacy_ledger:
            handle = ensure_ledger_chunk(store, qid)
            store.drafts.edit_text(
                handle, legacy_text, source={"reason": "test-seed-legacy"}
            )
        did = dossier_ref_id(store, qid)
        if legacy_ledger:
            assert did is not None
        else:
            assert did is None

        scene = Scene(cell=Cell(np.eye(3) * 10))
        scene.atoms["aC1"] = Atom(
            label="aC1", element="C", frac=np.array([0.0, 0.0, 0.5])
        )
        candidate, _ = store.structure_save(
            slug="legacy-dryrun-candidate",
            title="Legacy dry-run candidate",
            scene=scene,
            version=1,
            card_text="A candidate without a canonical geometry hash",
        )
        store.add_link(src_ref_id=candidate.id, dst_ref_id=qid, relation="serves")

        dispatch = Mock(side_effect=AssertionError("model dispatch on a dry run"))
        matcher = Mock(side_effect=AssertionError("skill matching on a dry run"))
        hash_geometry = Mock(wraps=canonical.geom_hash_c)
        monkeypatch.setattr(DispatchClient, "complete", dispatch)
        monkeypatch.setattr(autoskill, "active", lambda: False)
        monkeypatch.setattr(injection, "match_sections", matcher)
        monkeypatch.setattr(canonical, "geom_hash_c", hash_geometry)

        def _counts() -> tuple[int, int, int]:
            with store.pool.connection() as conn:
                refs = conn.execute("SELECT count(*) FROM refs").fetchone()[0]
                chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
                calls = conn.execute("SELECT count(*) FROM llm_call_log").fetchone()[0]
            return int(refs), int(chunks), int(calls)

        def _dossier_chunks() -> list[tuple[int, str, Any]]:
            if did is None:
                return []
            return [
                (chunk.chunk_id, chunk.text, chunk.meta)
                for chunk in store.drafts.reading_order(did)
            ]

        ledger_before = _dossier_chunks()
        if legacy_ledger:
            assert any(text == legacy_text for _, text, _ in ledger_before)
        meta_before = store.get_ref(kind="structure", id=candidate.id).meta
        assert "geom_hash_c" not in meta_before
        before = _counts()
        body = h.get(id=qid, view="tick-dryrun", args={"budget": 10000}).body
        assert _counts() == before
        assert dossier_ref_id(store, qid) == did
        assert _dossier_chunks() == ledger_before
        assert store.get_ref(kind="structure", id=candidate.id).meta == meta_before
        hash_geometry.assert_called()
        dispatch.assert_not_called()
        matcher.assert_not_called()
        assert body.startswith("dry run: no model called, nothing written")
        assert "A dry-run striving" in body
        assert "first notebook line" in body
        if legacy_ledger:
            assert "Check the legacy candidate again" in body
        else:
            assert "(no dossier yet)" in body
        with pytest.raises(NotFound):
            h.get(id=999999999, view="tick-dryrun")

    def test_dryrun_ledger_keeps_live_nodes_beside_legacy_text(
        self, store: Any
    ) -> None:
        """Interrupted migration: live node chunks plus leftover legacy text
        load together (handles kept), without writing."""
        from precis.quest.dossier import (
            _write_node_chunk,
            dossier_ref_id,
            ensure_ledger_chunk,
            read_ledger_nodes,
        )

        h = _handler(store)
        qid = _created_id(h.put(text="A mixed-ledger striving"))
        handle = ensure_ledger_chunk(store, qid)
        did = dossier_ref_id(store, qid)
        assert did is not None
        live = _write_node_chunk(store, did, handle, "Live node", "open")
        store.drafts.edit_text(
            handle,
            "## Open\n- Live node\n- Legacy only node\n",
            source={"reason": "test-seed-legacy"},
        )
        before = [c.chunk_id for c in store.drafts.reading_order(did)]
        nodes = read_ledger_nodes(store, qid, heal=False)
        texts = {n.text: n for n in nodes}
        assert set(texts) == {"Live node", "Legacy only node"}
        assert texts["Live node"].handle == str(live.handle)
        assert [c.chunk_id for c in store.drafts.reading_order(did)] == before

    def test_quest_help_lists_tickdryrun(self) -> None:
        """td767061 — the skill documents the dry-run view and the handler
        serves it."""
        from precis.handlers.quest import _QUEST_CONCRETE_VIEWS
        from tests._skill_roots import skill_path

        skill = skill_path("precis-quest-help").read_text(encoding="utf-8")
        assert "view='tick-dryrun'" in skill
        assert "tick-dryrun" in _QUEST_CONCRETE_VIEWS


def test_operating_conditions_refusal_names_the_meta_shape() -> None:
    """M3 burn-down (gr494831): meta.operating_conditions errors carry next=."""
    import pytest

    from precis.errors import BadInput
    from precis.handlers.quest import _check_operating_conditions

    with pytest.raises(BadInput, match="finite numbers") as exc:
        _check_operating_conditions(
            {"operating_conditions": {"U_RHE": "high", "pH": 7}}
        )
    assert exc.value.next is not None
    assert "operating_conditions" in str(exc.value.next)
