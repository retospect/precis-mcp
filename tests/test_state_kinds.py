"""Tests for the slimmer phase-5 state kinds (gripe, oracle, conv).

Heavy lifting (CRUD shape) lives in `_NumericRefHandler`, exercised
already via `test_memory.py` and `test_todo.py`. These tests verify
the *unique* behaviour of each leaf handler — list views, slug
addressing, view paths.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from typing import Any

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput, NotFound
from precis.handlers.conversation import ConversationHandler
from precis.handlers.gripe import GripeHandler
from precis.handlers.job import JobHandler
from precis.handlers.oracle import OracleHandler
from precis.handlers.presentation import PresentationHandler
from precis.store import Store, Tag
from precis.store.types import ChunkInsert
from tests._refs import insert_gripe
from tests.conftest import _active_dsn, chunk_handle, record_handle

# ── GripeHandler — first-class bug tracker ──────────────────────────


def _hint_calls(text: str | list[str] | None) -> list[tuple[str, dict[str, Any]]]:
    """Every call ``text`` advertises, as ``(verb, kwargs)`` in the handler's words.

    Reads either call form through ``tests.hintcheck.parse_hint``, so an
    assert on a hint holds whatever text the product renders it in.
    """
    from tests.hintcheck import extract_hints, parse_hint

    body = "\n".join([text] if isinstance(text, str) else text or [])
    return [parse_hint(h) for h in extract_hints(body, whole_body=True)]


def _fix_gripe_offers(text: str) -> list[dict[str, Any]]:
    """The ``fix_gripe`` hand-off calls ``text`` advertises (their kwargs)."""
    return [
        kw
        for verb, kw in _hint_calls(text)
        if verb == "put"
        and kw.get("kind") == "job"
        and kw.get("job_type") == "fix_gripe"
    ]


class TestGripe:
    """Gripe is the project's bug tracker (since migration 0005).

    The body and the append-only comment timeline live as chunks
    (`gripe_body` for the body, `gripe_comment` for each comment).
    Standard CRUD shape via NumericRefHandler; the gripe-specific
    behaviour we verify here is the chunk-based timeline and the
    `put(id=N, text=...)` comment-append idiom.
    """

    @pytest.fixture
    def gripe(self, hub: Hub) -> GripeHandler:
        return GripeHandler(hub=hub)

    def test_put_creates_a_gripe_with_body_chunk(self, gripe: GripeHandler) -> None:
        r = gripe.put(text="VS Code keeps reloading the workspace")
        assert "id=" in r.body
        refs = gripe.store.list_refs(kind="gripe", limit=10)
        ref = next(r for r in refs if "VS Code" in r.title)
        # Body materialises as a chunk so the embed + chunk_keywords
        # workers can index it for search.
        blocks = gripe.store.chunks.list_chunks_for_ref(ref.id)
        assert len(blocks) == 1
        assert blocks[0].chunk_kind == "gripe_body"
        assert "VS Code" in blocks[0].text

    def test_put_text_and_body_join_like_todo(self, gripe: GripeHandler) -> None:
        """gr515699: ``text=`` the title/first line + ``body=`` the
        details join into one prose field (the todo put split), instead
        of refusing both spellings together."""
        gripe.put(
            text="kwarg parity refuses gripe.put(new=) over args=",
            body="seen on the fleet builder; the ledger calls it unreachable",
        )
        ref = gripe.store.list_refs(kind="gripe", limit=10)[0]
        assert "kwarg parity" in ref.title
        blocks = gripe.store.chunks.list_chunks_for_ref(ref.id)
        assert "kwarg parity" in blocks[0].text
        assert "the ledger calls it unreachable" in blocks[0].text

    def test_put_body_alone_files_the_gripe(self, gripe: GripeHandler) -> None:
        """``body=`` alone is the whole prose — the same shape the old
        body→text dispatch alias produced."""
        gripe.put(body="whole gripe carried on body=")
        ref = gripe.store.list_refs(kind="gripe", limit=10)[0]
        assert "whole gripe" in ref.title

    def test_default_status_open_tag(self, gripe: GripeHandler) -> None:
        """New gripes start at STATUS:open, like todos."""
        gripe.put(text="anything")
        refs = gripe.store.list_refs(kind="gripe", limit=10)
        tags = gripe.store.tags_for(refs[0].id)
        assert any("STATUS:open" in str(t) for t in tags)

    def test_put_project_writes_the_open_axis(self, gripe: GripeHandler) -> None:
        """gr543639: ``args={'project': …}`` → the open ``project:<slug>``
        tag, normalised; omitted writes no tag (the ``precis`` default)."""
        gripe.put(text="catpath import drops unicode", project="Cat Path")
        cat = gripe.store.list_refs(kind="gripe", limit=10)[0]
        assert any(t.value == "project:cat-path" for t in gripe.store.tags_for(cat.id))
        gripe.put(text="a precis gripe with no project arg")
        other = next(
            r for r in gripe.store.list_refs(kind="gripe", limit=10) if r.id != cat.id
        )
        assert not any(
            t.value.startswith("project:") for t in gripe.store.tags_for(other.id)
        )

    def test_put_project_refused_on_comment_append(self, gripe: GripeHandler) -> None:
        gripe.put(text="a gripe to comment on")
        gid = gripe.store.list_refs(kind="gripe", limit=10)[0].id
        with pytest.raises(BadInput, match="project= is not accepted"):
            gripe.put(id=gid, text="correction", project="catpath")

    def test_search_args_project_filters(self, gripe: GripeHandler) -> None:
        """``search(kind='gripe', args={'project': 'catpath'})`` filters;
        ``'precis'`` reaches tagged-precis AND untagged-defaulted rows."""
        gripe.put(text="catpath bug", project="catpath")
        cat_id = int(gripe.store.list_refs(kind="gripe", limit=10)[0].id)
        gripe.put(text="explicitly precis", project="precis")
        tagged_id = int(
            next(
                r.id
                for r in gripe.store.list_refs(kind="gripe", limit=10)
                if r.id != cat_id
            )
        )
        default_id = int(insert_gripe(gripe.store, "defaulted — no tag").id)
        cat = gripe.search(project="catpath", status="*")
        assert f"gr{cat_id}" in cat.body and f"gr{default_id}" not in cat.body
        precis = gripe.search(project="precis", status="*")
        assert f"gr{cat_id}" not in precis.body
        assert f"gr{tagged_id}" in precis.body
        assert f"gr{default_id}" in precis.body

    def test_put_with_id_appends_comment_chunk(self, gripe: GripeHandler) -> None:
        gripe.put(text="paper slug NotFound has no near-match suggestions")
        refs = gripe.store.list_refs(kind="gripe", limit=10)
        gripe_id = refs[0].id
        gripe.put(id=gripe_id, text="only triggers when the slug has a hyphen")
        blocks = gripe.store.chunks.list_chunks_for_ref(gripe_id)
        assert len(blocks) == 2
        assert blocks[0].chunk_kind == "gripe_body"
        assert blocks[1].chunk_kind == "gripe_comment"
        assert "hyphen" in blocks[1].text

    def test_get_renders_body_plus_comment_timeline(self, gripe: GripeHandler) -> None:
        gripe.put(text="search drops duplicate hits")
        refs = gripe.store.list_refs(kind="gripe", limit=10)
        gripe_id = refs[0].id
        gripe.put(id=gripe_id, text="reproduces on HNSW ties")
        gripe.put(id=gripe_id, text="ranking comparator needs a tiebreaker")
        # gr499040: the bare get is the title card; view='full' is the
        # complete read (body + every comment, oldest first).
        card = gripe.get(id=gripe_id).body
        assert "title: search drops duplicate hits" in card
        assert "comments: 2" in card
        body = gripe.get(id=gripe_id, view="full").body
        assert "search drops duplicate hits" in body
        assert "## comment 1" in body
        assert "reproduces on HNSW ties" in body
        assert "## comment 2" in body
        assert "tiebreaker" in body

    # ── status default + truncation cue (gripe search ergonomics) ──

    def _retag_status(self, gripe: GripeHandler, ref_id: int, value: str) -> None:
        """Flip a gripe's STATUS closed-axis tag to ``value``."""
        gripe.store.add_tag(
            ref_id, Tag.closed("STATUS", value), replace_prefix=True, set_by="agent"
        )

    def test_prio_tag_syncs_to_column(self, gripe: GripeHandler) -> None:
        """A ``PRIO:`` tag on a gripe writes the canonical ``prio`` column
        (not a decorative tag row) — the trigger the backlog groomer reads."""
        gripe.put(text="ingest drops the last page of long PDFs")
        gid = int(gripe.store.list_refs(kind="gripe", limit=1)[0].id)

        gripe.tag(id=gid, add=["PRIO:high"])
        ref = gripe.store.get_ref(kind="gripe", id=gid)
        assert ref is not None and ref.prio == 3  # PRIO:high → 3

        # A bare PRIO:* in remove clears the column back to NULL.
        gripe.tag(id=gid, remove=["PRIO:high"])
        ref = gripe.store.get_ref(kind="gripe", id=gid)
        assert ref is not None and ref.prio is None

    def test_bare_status_remove_is_bad_input(self, gripe: GripeHandler) -> None:
        """Removing a gripe's only STATUS is refused up front (the 0176
        trigger would otherwise fail the commit with a raw check_violation);
        remove + replacement add in one call still works."""
        gripe.put(text="status remove probe")
        gid = int(gripe.store.list_refs(kind="gripe", limit=1)[0].id)

        with pytest.raises(BadInput, match="always has one STATUS") as exc:
            gripe.tag(id=gid, remove=["STATUS:open"])
        assert (
            "tag",
            {"kind": "gripe", "id": gid, "add": ["STATUS:wontfix"]},
        ) in _hint_calls(exc.value.next)

        gripe.tag(id=gid, remove=["STATUS:open"], add=["STATUS:triaged"])
        tags = {str(t) for t in gripe.store.tags_for(gid)}
        assert "STATUS:triaged" in tags and "STATUS:open" not in tags

    def test_prio_tag_at_create_syncs_to_column(self, gripe: GripeHandler) -> None:
        gripe.put(text="search 500s on a bare percent sign", tags=["PRIO:urgent"])
        ref = gripe.store.list_refs(kind="gripe", limit=1)[0]
        assert ref.prio == 1  # PRIO:urgent → 1

    def test_search_defaults_to_status_open(self, gripe: GripeHandler) -> None:
        """A bare gripe search filters to the live cohort — 'open' means
        every non-terminal STATUS (gr530682), not the literal
        STATUS:open tag — and says so in the header."""
        gripe.put(text="alpha fluxcap misfires on cold boot")  # open
        gripe.put(text="beta fluxcap wontfix by design")
        gripe.put(text="gamma fluxcap already triaged")
        gripe.put(text="delta fluxcap ready for a fix")
        for title, status in (
            ("beta", "wontfix"),
            ("gamma", "triaged"),
            ("delta", "ready_for_fix"),
        ):
            ref = next(
                r
                for r in gripe.store.list_refs(kind="gripe", limit=10)
                if title in r.title
            )
            self._retag_status(gripe, ref.id, status)

        body = gripe.search(q="fluxcap").body
        assert "alpha fluxcap" in body
        assert "gamma fluxcap" in body  # triaged is live, not hidden
        assert "delta fluxcap" in body  # ready_for_fix is live too
        assert "beta fluxcap" not in body  # wontfix excluded by the default
        assert "default status='open'" in body
        assert "status='*'" in body  # the widen hint

    # ── mode= on put: redundant-but-unambiguous confirmation (gr338441) ──

    def test_put_mode_create_is_a_noop_on_the_create_branch(
        self, gripe: GripeHandler
    ) -> None:
        r = gripe.put(text="mode='create' with no id= should just work", mode="create")
        assert "id=" in r.body
        refs = gripe.store.list_refs(kind="gripe", limit=10)
        assert any("mode='create'" in ref.title for ref in refs)

    def test_put_mode_comment_is_a_noop_on_the_append_branch(
        self, gripe: GripeHandler
    ) -> None:
        gripe.put(text="a gripe to comment on")
        gid = int(gripe.store.list_refs(kind="gripe", limit=1)[0].id)
        gripe.put(id=gid, text="confirmed via mode='comment'", mode="comment")
        blocks = gripe.store.chunks.list_chunks_for_ref(gid)
        assert blocks[1].chunk_kind == "gripe_comment"
        assert "confirmed via mode='comment'" in blocks[1].text

    def test_put_mode_create_with_id_is_a_mismatch(self, gripe: GripeHandler) -> None:
        gripe.put(text="a gripe to comment on")
        gid = int(gripe.store.list_refs(kind="gripe", limit=1)[0].id)
        with pytest.raises(BadInput, match="id-presence selects the branch") as ei:
            gripe.put(id=gid, text="oops", mode="create")
        # The next= hint must name the branch id= actually selected —
        # the comment form, carrying the caller's id.
        assert (
            "put",
            {"kind": "gripe", "id": gid, "text": "..."},
        ) in _hint_calls(ei.value.next)

    def test_put_mode_comment_without_id_is_a_mismatch(
        self, gripe: GripeHandler
    ) -> None:
        with pytest.raises(BadInput, match="id-presence selects the branch") as ei:
            gripe.put(text="oops", mode="comment")
        # No id= given, so the hint must show the create form (no id=).
        assert _hint_calls(ei.value.next) == [("put", {"kind": "gripe", "text": "..."})]

    def test_search_status_star_widens(self, gripe: GripeHandler) -> None:
        """status='*' drops the implicit STATUS filter — every status."""
        gripe.put(text="alpha fluxcap misfires on cold boot")
        gripe.put(text="beta fluxcap wontfix by design")
        beta = next(
            r
            for r in gripe.store.list_refs(kind="gripe", limit=10)
            if "beta" in r.title
        )
        self._retag_status(gripe, beta.id, "wontfix")

        body = gripe.search(q="fluxcap", status="*").body
        assert "alpha fluxcap" in body
        assert "beta fluxcap" in body
        # No implicit default was applied, so no default-status hint.
        assert "default status" not in body

    def test_search_explicit_status_selects_cohort(self, gripe: GripeHandler) -> None:
        """An explicit status= picks that cohort and suppresses the hint."""
        gripe.put(text="alpha fluxcap misfires on cold boot")
        gripe.put(text="beta fluxcap wontfix by design")
        beta = next(
            r
            for r in gripe.store.list_refs(kind="gripe", limit=10)
            if "beta" in r.title
        )
        self._retag_status(gripe, beta.id, "wontfix")

        body = gripe.search(q="fluxcap", status="wontfix").body
        assert "beta fluxcap" in body
        assert "alpha fluxcap" not in body
        assert "default status" not in body  # caller chose it explicitly

    def test_explicit_status_overrides_conflicting_tag(
        self, gripe: GripeHandler
    ) -> None:
        """An explicit status= wins over a conflicting STATUS: tag rather
        than AND-ing to an unsatisfiable (silently empty) filter."""
        gripe.put(text="alpha fluxcap misfires on cold boot")
        gripe.put(text="beta fluxcap wontfix by design")
        beta = next(
            r
            for r in gripe.store.list_refs(kind="gripe", limit=10)
            if "beta" in r.title
        )
        self._retag_status(gripe, beta.id, "wontfix")

        # status='wontfix' must win over tags=['STATUS:open'] → the
        # wontfix cohort, not zero rows.
        body = gripe.search(q="fluxcap", status="wontfix", tags=["STATUS:open"]).body
        assert "beta fluxcap" in body
        assert "alpha fluxcap" not in body

    def test_truncation_count_is_exact_under_chunk_overfetch(
        self, gripe: GripeHandler
    ) -> None:
        """No false cue when a ref's many matching chunks saturate the
        over-fetch pool: the distinct-ref total is an exact COUNT, so a
        set where every tagged ref matches q shows no truncation cue.

        page_size=1 → over-fetch 5 chunks; 3 gripes × 2 matching chunks
        each = 6 chunks > 5, so len(best_by_ref) over the capped pool
        would undercount and (pre-fix) fire a spurious cue.
        """
        for i in range(3):
            gripe.put(text=f"zephyr breeze body {i}")
            gid = next(
                r
                for r in gripe.store.list_refs(kind="gripe", limit=10)
                if f"body {i}" in r.title
            ).id
            gripe.put(id=gid, text=f"zephyr breeze comment {i}")

        body = gripe.search(q="zephyr", page_size=1).body
        # All 3 open gripes match q → q didn't narrow → no cue.
        assert "⚠" not in body

    def test_search_q_truncation_cue_names_full_tag_total(
        self, gripe: GripeHandler
    ) -> None:
        """The bug behind this: q= over a tag filter silently under-counts.

        Four open gripes, only two containing 'zephyr'. Searching
        q='zephyr' returns 2 — but the cue must name the full tagged
        population (4) and point at the drop-q enumeration, so a triage
        sweep can't conclude the backlog is nearly clear.
        """
        gripe.put(text="zephyr breeze one")
        gripe.put(text="zephyr breeze two")
        gripe.put(text="unrelated gust three")
        gripe.put(text="unrelated gust four")

        body = gripe.search(q="zephyr").body
        assert "2 of 4" in body
        assert "⚠" in body
        assert "drop q" in body
        # The scope is the live cohort, so the drop-q enumeration is the
        # queryless browse — not a STATUS:open pin (gr530682).
        assert 'search {"t": "gripe"}' in body

    def test_search_no_cue_when_q_matches_whole_tag_set(
        self, gripe: GripeHandler
    ) -> None:
        """No truncation cue when q= didn't actually drop anything."""
        gripe.put(text="zephyr breeze one")
        gripe.put(text="zephyr breeze two")

        body = gripe.search(q="zephyr").body
        assert "⚠" not in body

    def test_list_by_tags_no_q_enumerates_full_set(self, gripe: GripeHandler) -> None:
        """The no-q form stays a complete enumeration (the correct path)."""
        for i in range(3):
            gripe.put(text=f"zephyr breeze {i}")
        gripe.put(text="unrelated gust")
        # tags=['STATUS:open'] with no q → recency list of all 4 open.
        body = gripe.search(tags=["STATUS:open"]).body
        assert "4 gripe entries tagged" in body
        assert "⚠" not in body  # no q, no truncation

    # ── page= threading on the tag-scoped/status-scoped listing path
    # (gr204291: page= was accepted by search() but dropped on the
    # floor for every tag-scoped listing — page=2 silently re-showed
    # page=1's rows). ────────────────────────────────────────────────

    def test_search_page_default_matches_explicit_page1(
        self, gripe: GripeHandler
    ) -> None:
        """``page=1`` (the default) renders exactly like omitting it."""
        for i in range(4):
            gripe.put(text=f"gust entry {i}")
        default_body = gripe.search(tags=["STATUS:open"], page_size=2).body
        explicit_body = gripe.search(tags=["STATUS:open"], page_size=2, page=1).body
        assert default_body == explicit_body
        assert "2 of 4" in default_body
        assert "rows" not in default_body  # page=1 keeps the plain "N of K" form

    def test_search_page2_returns_next_rows_disjoint_from_page1(
        self, gripe: GripeHandler
    ) -> None:
        """``page=2`` must advance past page 1's rows, not repeat them."""
        for i in range(6):
            gripe.put(text=f"zephyr breeze {i}")
        page1 = gripe.search(tags=["STATUS:open"], page_size=2, page=1).body
        page2 = gripe.search(tags=["STATUS:open"], page_size=2, page=2).body

        titles1 = {
            f"zephyr breeze {i}" for i in range(6) if f"zephyr breeze {i}" in page1
        }
        titles2 = {
            f"zephyr breeze {i}" for i in range(6) if f"zephyr breeze {i}" in page2
        }
        assert len(titles1) == 2
        assert len(titles2) == 2
        assert titles1.isdisjoint(titles2)
        # The header must make the window explicit rather than lying
        # with a bare "2 of 6" that reads as "the first 2".
        assert "rows 3-4 of 6" in page2

    def test_search_page_beyond_end_is_graceful_with_total(
        self, gripe: GripeHandler
    ) -> None:
        """A page past the last row returns an empty listing, not an
        error — and still names the total so it can't be misread as
        an empty tag set."""
        for i in range(6):
            gripe.put(text=f"zephyr breeze {i}")
        body = gripe.search(tags=["STATUS:open"], page_size=2, page=4).body
        assert "zephyr breeze" not in body
        assert "6 total" in body
        assert "page 4" in body

    # ── open view: PRIO then oldest first, with an age summary (2026-10-18
    # audit: the newest-20 page hid the oldest 44 of 64) ─────────────────

    def _age(self, gripe: GripeHandler, ref_id: int, days: int) -> None:
        with gripe.store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET created_at = now() - make_interval(days => %s) "
                "WHERE ref_id = %s",
                (days, ref_id),
            )

    def _gid(self, gripe: GripeHandler, text: str) -> int:
        gripe.put(text=text)
        return int(
            next(
                r
                for r in gripe.store.list_refs(kind="gripe", limit=50)
                if r.title == text
            ).id
        )

    def test_open_view_sorts_drain(self, gripe: GripeHandler) -> None:
        """gr595573: /open and queryless search share the drain order —
        explicit PRIO first, then size, then oldest."""
        fresh = self._gid(gripe, "fresh unprioritised")
        old = self._gid(gripe, "old unprioritised")
        urgent = self._gid(gripe, "urgent but new")
        self._age(gripe, old, 10)
        self._age(gripe, fresh, 1)
        gripe.tag(id=urgent, prio=1)
        # A fresh comment must not lift the fresh gripe above the old one.
        gripe.put(id=fresh, text="bump")

        for body in (
            gripe.get(id="/open").body,
            gripe.search(tags=["STATUS:open"]).body,
        ):
            pos = [body.index(t) for t in ("urgent but new", "old unprio", "fresh unp")]
            assert pos == sorted(pos), body

        assert "(by drain)" in gripe.get(id="/open").body
        recency = gripe.search(tags=["STATUS:open"], sort="recency").body
        assert "(by recency)" in recency

    def test_open_view_summary_line(self, gripe: GripeHandler) -> None:
        ids = [self._gid(gripe, f"summary probe {i}") for i in range(4)]
        self._age(gripe, ids[0], 9)
        self._age(gripe, ids[1], 5)
        body = gripe.search(tags=["STATUS:open"], page_size=3).body
        # page= hints were removed in 26eab85d4: the summary still says
        # more rows exist, and the footer names a refine step — nothing
        # in the view prints page=.
        assert (
            f"4 open · 2 older than 3d · oldest gr{ids[0]} (9 days) · "
            "1 more past this page"
        ) in body
        assert "narrow with tags=/status=" in body
        assert "page=" not in body
        # No rows past the page → no hidden-rows clause.
        assert "past this page" not in gripe.get(id="/open").body

    def test_open_view_pages(self, gripe: GripeHandler) -> None:
        """gr497175: ``get(id='/open', page=N)`` windows the list."""
        for i in range(25):
            gripe.put(text=f"pager probe {i:02d}")
        p1 = gripe.get(id="/open", page=1).body
        p2 = gripe.get(id="/open", page=2).body

        def rows(body: str) -> set[str]:
            return {ln for ln in body.splitlines() if "pager probe" in ln}

        assert rows(p1) and rows(p2)
        assert not rows(p1) & rows(p2)
        assert len(rows(p1)) + len(rows(p2)) == 25
        assert "page 1 of 2 · 25 total" in p1
        assert "page 2 of 2 · 25 total · last page" in p2
        assert gripe.get(id="/wontfix", page=2).result_count == 0
        with pytest.raises(BadInput):
            gripe.get(id="/open", page=0)
        with pytest.raises(BadInput, match="no pages"):
            gripe.get(id="/recent", page=2)

    def test_open_means_every_nonterminal_status(self, gripe: GripeHandler) -> None:
        """gr530682: ``/open`` and ``status='open'`` select the live
        cohort — every non-terminal STATUS — not the literal
        ``STATUS:open`` tag. Triage moves filings to triaged/
        ready_for_fix, so a literal pin reported an empty tracker
        while the backlog was full."""
        live = ("open", "triaged", "ready_for_fix", "in_review", "verify")
        for status in (*live, "done", "wontfix"):
            gripe.put(text=f"lifecycle probe {status}")
            gid = next(
                r
                for r in gripe.store.list_refs(kind="gripe", limit=20)
                if f"lifecycle probe {status}" in r.title
            )
            self._retag_status(gripe, gid.id, status)

        for body in (
            gripe.get(id="/open").body,
            gripe.search(status="open").body,
            gripe.search(q="lifecycle probe").body,
        ):
            for status in live:
                assert f"lifecycle probe {status}" in body, body
            assert "lifecycle probe done" not in body
            assert "lifecycle probe wontfix" not in body

        # The literal STATUS:open cohort stays reachable via the tag pin.
        pinned = gripe.search(tags=["STATUS:open"]).body
        assert "lifecycle probe open" in pinned
        assert "lifecycle probe triaged" not in pinned

    def test_create_ack_hints_round_trip(
        self, gripe: GripeHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The ack used to advertise ``link='gripe'+':N'`` — a BinOp
        the literals-only command parser rejects. Now both the
        ``link=`` (real id, D3 shortcut) and the
        ``target=`` (unknowable other-gripe id) render as single string
        literals — the latter a quoted ``<gripe-handle>`` template."""
        from tests.hintcheck import assert_hints_round_trip

        # gr549582: the fix_gripe hand-off is advertised only when the
        # submit path would accept it — wire the lane env so the hint
        # renders here (the lane-off case is pinned below).
        monkeypatch.setenv("PRECIS_FIX_WORK_DIR", "/tmp/precis-fix-work")
        monkeypatch.setenv("PRECIS_FIX_REPO_DIR", "/tmp/precis-mcp")
        monkeypatch.delenv("PRECIS_FIX_REPOS", raising=False)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")

        resp = gripe.put(text="hint round-trip regression fixture")
        gid = int(gripe.store.list_refs(kind="gripe", limit=1)[0].id)

        def dispatch(verb: str, kwargs: dict[str, Any]) -> object:
            kwargs = dict(kwargs)
            kwargs.pop("kind", None)
            return getattr(gripe, verb)(**kwargs)

        hints = assert_hints_round_trip(resp.body, dispatch, whole_body=True)
        from tests.hintcheck import parse_hint

        parsed = [parse_hint(h) for h in hints]
        job_hints = [kw for verb, kw in parsed if verb == "put" and kw["kind"] == "job"]
        assert job_hints, f"expected the fix_gripe hand-off hint: {hints!r}"
        assert job_hints[0]["link"] == f"gripe:{gid}"
        link_hints = [kw for verb, kw in parsed if verb == "link"]
        assert link_hints, f"expected the supersedes hint: {hints!r}"
        assert link_hints[0]["target"] == "<gripe-handle>"

    def test_create_ack_drops_fix_gripe_offer_when_lane_cannot_run(
        self, gripe: GripeHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr549582: on a process where the fix lane can't run
        (``PRECIS_FIX_WORK_DIR`` unset — the session MCP), the create
        ack must not advertise a ``put(kind='job', job_type='fix_gripe')``
        the submit path would only refuse; the other hints stay."""
        for var in (
            "PRECIS_FIX_WORK_DIR",
            "PRECIS_FIX_REPO_DIR",
            "PRECIS_FIX_REPOS",
        ):
            monkeypatch.delenv(var, raising=False)
        resp = gripe.put(text="lane-off hand-off suppression fixture")
        assert _fix_gripe_offers(resp.body) == []
        assert "append a comment" in resp.body
        assert "supersedes" in resp.body

    def test_create_ack_offer_needs_only_the_lane_env(
        self, gripe: GripeHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The offer's contract is the light pair — the name registered
        plus ``PRECIS_FIX_WORK_DIR`` set. Repo resolution and
        ``ANTHROPIC_API_KEY`` stay with ``validate_submit`` on the real
        put; their absence no longer hides the hint."""
        monkeypatch.setenv("PRECIS_FIX_WORK_DIR", "/tmp/precis-fix-work")
        for var in ("PRECIS_FIX_REPO_DIR", "PRECIS_FIX_REPOS", "ANTHROPIC_API_KEY"):
            monkeypatch.delenv(var, raising=False)
        resp = gripe.put(text="armed lane, unverified submit")
        assert _fix_gripe_offers(resp.body)

    def test_create_ack_offer_never_calls_get_job_type(
        self, gripe: GripeHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The probe is the light predicate pair, not the lazy loader —
        a ``get_job_type`` that explodes must not change the ack."""
        import precis.workers.job_types as job_types

        def _boom(name: str) -> object:
            raise AssertionError(f"offer probed get_job_type({name!r})")

        monkeypatch.setattr(job_types, "get_job_type", _boom)
        monkeypatch.setenv("PRECIS_FIX_WORK_DIR", "/tmp/precis-fix-work")
        resp = gripe.put(text="offer stays off the loader")
        assert _fix_gripe_offers(resp.body)

    def test_create_ack_does_not_import_fix_gripe_chain(self, store: Store) -> None:
        """r185 regression, runtime leg: filing a gripe must not import
        the fix_gripe job-type module — its chain
        (``utils.claude_agent`` → ``utils.llm.router``) is what made
        every CLI building a GripeHandler reach the router unbound.
        Fresh interpreter, lane env armed (the armed path is the one
        that used to probe ``validate_submit``), real put: the hint
        renders and no ``job_types`` leaf module is loaded.
        (``utils.llm.router``/``claude_agent`` are not asserted —
        ``handlers._eye`` imports them at module level regardless.)"""
        code = textwrap.dedent(
            """
            import json
            import os
            import sys

            from precis.dispatch import Hub
            from precis.handlers.gripe import GripeHandler
            from precis.store import Store

            store = Store.connect(os.environ["PRECIS_ACK_DSN"])
            try:
                resp = GripeHandler(hub=Hub(store=store)).put(
                    text="import-light ack probe", new=True
                )
            finally:
                store.close()
            heavy = sorted(
                m
                for m in sys.modules
                if m.startswith("precis.workers.job_types.")
            )
            assert not heavy, f"ack pulled a job_types module: {heavy}"
            print(json.dumps(resp.body))
            """
        )
        env = dict(os.environ)
        env["PRECIS_ACK_DSN"] = _active_dsn()
        env["PRECIS_FIX_WORK_DIR"] = "/tmp/precis-fix-work"
        run = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=120,
            env=env,
        )
        assert run.returncode == 0, run.stderr
        assert _fix_gripe_offers(json.loads(run.stdout.splitlines()[-1]))

    def test_kindspec_is_first_class(self) -> None:
        """Regression guard: the v0 write-only KindSpec was inverted
        in migration 0005 / handler rewrite. If any of these flags
        drift back to False the dispatch boundary silently drops
        the verb."""
        spec = GripeHandler.spec
        assert spec.supports_put is True
        assert spec.supports_get is True
        assert spec.supports_search is True
        assert spec.supports_search_hits is True
        assert spec.supports_delete is True
        assert spec.supports_tag is True
        assert spec.supports_link is True


# ── JobHandler — offline-work substrate ─────────────────────────────


class TestJob:
    """JobHandler validates put at submit time.

    The validation paths don't need a real store — they reject
    before any DB write — so the rejection tests run without the
    `hub` fixture. The happy-path / DB-backed tests use the fixture
    and skip when no database is available.
    """

    @pytest.fixture
    def job(self, hub: Hub) -> JobHandler:
        return JobHandler(hub=hub)

    def test_kindspec_is_first_class(self) -> None:
        spec = JobHandler.spec
        assert spec.supports_put is True
        assert spec.supports_get is True
        assert spec.supports_search is True
        assert spec.supports_tag is True
        assert spec.supports_link is True
        assert spec.supports_delete is True

    def test_put_requires_job_type(self) -> None:
        # Validation runs before any store access, so we don't need
        # the hub fixture for this rejection path.
        handler = JobHandler.__new__(JobHandler)
        # Store-less handler: the validation we want to verify
        # runs before store access.
        with pytest.raises(BadInput, match="requires job_type"):
            handler.put()

    def test_put_rejects_unknown_job_type(self) -> None:
        handler = JobHandler.__new__(JobHandler)
        with pytest.raises(BadInput, match="unknown job_type"):
            handler.put(job_type="simulate_warp_drive", link="gripe:1", rel="fixes")

    def test_put_rejects_incompatible_executor(self) -> None:
        handler = JobHandler.__new__(JobHandler)
        with pytest.raises(
            BadInput,
            match=r"does not support executor 'slurm'|unknown executor 'slurm'",
        ):
            handler.put(
                job_type="fix_gripe",
                executor="slurm",
                link="gripe:1",
                rel="fixes",
            )

    def test_put_rejects_id_present(self) -> None:
        handler = JobHandler.__new__(JobHandler)
        with pytest.raises(BadInput, match="put on existing job"):
            handler.put(id=42)

    def test_put_rejects_fix_gripe_without_link(self) -> None:
        handler = JobHandler.__new__(JobHandler)
        with pytest.raises(BadInput, match="fix_gripe requires link"):
            handler.put(job_type="fix_gripe")

    def test_fix_gripe_env_refusal_names_the_route_that_works(
        self,
        job: JobHandler,
        store: Store,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """gr549582: a ``fix_gripe`` put refused on deployment env
        (the caller cannot set ``PRECIS_FIX_WORK_DIR`` on the server)
        carries a ``next=`` naming the route that works — the
        gripe-fix loop — instead of the generic "retry the same put"."""
        for var in (
            "PRECIS_FIX_WORK_DIR",
            "PRECIS_FIX_REPO_DIR",
            "PRECIS_FIX_REPOS",
        ):
            monkeypatch.delenv(var, raising=False)
        gid = insert_gripe(store, "lane-off refusal target").id
        with pytest.raises(BadInput, match="PRECIS_FIX_WORK_DIR") as exc_info:
            job.put(job_type="fix_gripe", link=f"gripe:{gid}", rel="fixes")
        assert "precis-gripe-loop-help" in str(exc_info.value.next or "")

    def test_search_link_only_no_q_lists_linked_jobs(
        self, job: JobHandler, store: Store
    ) -> None:
        """``search(kind='job', link='gripe:N')`` alone must enumerate
        the jobs linked to that gripe, not raise — precis-job-help /
        precis-fix-gripe-help document exactly this call as "history of
        fix attempts for a gripe" (gr311342)."""
        from precis.utils import handle_registry

        gripe = insert_gripe(store, "a bug")
        other_gripe = insert_gripe(store, "another bug")
        linked_job = store.insert_ref(kind="job", slug=None, title="fix_gripe (linked)")
        unrelated_job = store.insert_ref(
            kind="job", slug=None, title="fix_gripe (unrelated)"
        )
        store.add_link(
            src_ref_id=linked_job.id,
            dst_ref_id=gripe.id,
            relation="fixes",
            set_by="agent",
        )
        store.add_link(
            src_ref_id=unrelated_job.id,
            dst_ref_id=other_gripe.id,
            relation="fixes",
            set_by="agent",
        )

        resp = job.search(link=f"gripe:{gripe.id}")
        assert handle_registry.format_handle("job", linked_job.id) in resp.body
        assert handle_registry.format_handle("job", unrelated_job.id) not in resp.body

    def test_search_link_only_no_matches(self, job: JobHandler, store: Store) -> None:
        gripe = insert_gripe(store, "a bug")
        resp = job.search(link=f"gripe:{gripe.id}")
        assert "no job entries linked to" in resp.body

    def test_search_link_only_pages_true_db_level(
        self, job: JobHandler, store: Store
    ) -> None:
        """gr311344-sibling fix: ``search(link=...)`` must page via
        ``Store.linked_refs_page``'s DB-level LIMIT/OFFSET, same as the
        ``tags=`` path — page 2 must not re-show page 1's rows, and the
        header must show the actual row window (not a bare "2 of 5" that
        reads as "the first 2")."""
        gripe = insert_gripe(store, "a popular bug")
        for i in range(5):
            j = store.insert_ref(kind="job", slug=None, title=f"fix attempt {i}")
            store.add_link(
                src_ref_id=j.id, dst_ref_id=gripe.id, relation="fixes", set_by="agent"
            )

        page1 = job.search(link=f"gripe:{gripe.id}", page_size=2, page=1).body
        page2 = job.search(link=f"gripe:{gripe.id}", page_size=2, page=2).body

        titles1 = {i for i in range(5) if f"fix attempt {i}" in page1}
        titles2 = {i for i in range(5) if f"fix attempt {i}" in page2}
        assert len(titles1) == 2
        assert len(titles2) == 2
        assert titles1.isdisjoint(titles2)
        assert "rows 3-4 of 5" in page2

    def test_search_link_only_fetches_bounded_rows(
        self, job: JobHandler, store: Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A target with more links than ``page_size`` must be paged
        entirely inside SQL (``LIMIT``/``OFFSET``) — never by pulling
        every edge (``links_for``) onto the request thread and slicing
        in Python. Spy on both store methods to prove the bound."""
        gripe = insert_gripe(store, "a linky bug")
        for i in range(6):
            j = store.insert_ref(kind="job", slug=None, title=f"attempt {i}")
            store.add_link(
                src_ref_id=j.id, dst_ref_id=gripe.id, relation="fixes", set_by="agent"
            )

        seen_limits: list[int] = []
        real_page = store.linked_refs_page

        def _spy_page(ref_id: int, **kwargs: Any) -> Any:
            seen_limits.append(kwargs["limit"])
            return real_page(ref_id, **kwargs)

        links_for_calls: list[Any] = []
        real_links_for = store.links_for

        def _spy_links_for(*args: Any, **kwargs: Any) -> Any:
            links_for_calls.append((args, kwargs))
            return real_links_for(*args, **kwargs)

        monkeypatch.setattr(store, "linked_refs_page", _spy_page)
        monkeypatch.setattr(store, "links_for", _spy_links_for)

        job.search(link=f"gripe:{gripe.id}", page_size=2, page=1)

        assert seen_limits == [2]  # bounded to page_size, not the full 6-edge set
        assert links_for_calls == []  # never falls back to the unbounded reader

    def test_search_no_q_no_tags_no_link_lists_jobs(
        self, job: JobHandler, store: Store
    ) -> None:
        """gr709769: a bare ``search(kind='job', page=1, page_size=…)`` —
        the call shape the call-errors cluster kept re-issuing — is
        "what ran lately": the plain filtered listing
        (``_search_by_job_type`` with no ``job_type``), not the
        "requires q= or tags= or link=" refusal other kinds keep."""
        from precis.utils import handle_registry

        j = store.insert_ref(kind="job", slug=None, title="bare listing job")
        resp = job.search(page=1, page_size=25)
        assert "job entr" in resp.body
        assert handle_registry.format_handle("job", j.id) in resp.body
        assert "bare listing job" in resp.body

    def test_search_bare_listing_honors_tag_prefixes(
        self, job: JobHandler, store: Store
    ) -> None:
        """review td727851: ``args={'tag_prefixes': …}`` is validated by
        the base search but was dropped at the bare-listing hook — the
        listing rendered the default chips anyway. The bare job listing
        must honor the requested prefixes (the job_type-filtered and
        dated spellings still refuse the option explicitly)."""
        j = store.insert_ref(kind="job", slug=None, title="tagged listing job")
        store.add_tag(j.id, Tag.open("fix:gr709769"), set_by="system")
        store.add_tag(j.id, Tag.open("area:workers"), set_by="system")

        default = job.search(page=1, page_size=25).body
        assert "[area:workers]" in default
        assert "[fix:gr709769]" in default

        body = job.search(page=1, page_size=25, tag_prefixes="fix").body
        assert "[fix:gr709769]" in body
        assert "[area:workers]" not in body


# ── OracleHandler — slug-addressed, read-only ────────────────────────


class TestOracle:
    @pytest.fixture
    def oracle(self, hub: Hub) -> OracleHandler:
        return OracleHandler(hub=hub)

    def _seed_oracle(self, store: Store, slug: str, title: str, body_text: str) -> int:
        """Insert an oracle directly via the store — there's no put() yet."""
        with store.tx() as conn:
            ref = store.insert_ref(
                kind="oracle",
                slug=slug,
                title=title,
                meta={},
                conn=conn,
            )
            store.chunks.insert_chunks(
                ref.id, [ChunkInsert(ord=0, text=body_text)], conn=conn
            )
        return ref.id

    def test_get_renders_blocks(self, oracle: OracleHandler) -> None:
        self._seed_oracle(
            oracle.store,
            slug="reviewer-rigor",
            title="Rigor reviewer rubric",
            body_text="Verify every claim against its cited source.",
        )
        out = oracle.get(id="reviewer-rigor")
        assert record_handle(oracle.store, "reviewer-rigor", kind="oracle") in out.body
        assert "Verify every claim" in out.body

    def test_get_missing_404s(self, oracle: OracleHandler) -> None:
        with pytest.raises(NotFound, match="oracle slug 'nope'"):
            oracle.get(id="nope")

    def test_list_view(self, oracle: OracleHandler) -> None:
        self._seed_oracle(oracle.store, "a", "Oracle A", "body a")
        self._seed_oracle(oracle.store, "b", "Oracle B", "body b")
        out = oracle.get()
        # Headline pluralisation auto-resolves the legacy ``foo(s)``
        # template to ``2 oracles`` (MCP critic MINOR-C 2026-05-02).
        assert "2 oracles" in out.body
        assert "a" in out.body and "b" in out.body

    def test_list_empty(self, oracle: OracleHandler) -> None:
        out = oracle.get()
        assert "no oracles" in out.body

    # MCP critic MAJOR-$ (round 2): oracle bodies were previously
    # unbounded — get(id='stoic') returned all 16 entries verbatim
    # (~1750 tokens). The fix introduces per-entry addressing so each
    # call hits a single block (~50–200 tokens) while leaving the
    # full catalog one call away (view='index').

    def _seed_multi_oracle(
        self, store: Store, slug: str, title: str, entries: list[tuple[str, str]]
    ) -> int:
        """Seed an oracle with multiple entries (title, body) — mimics
        the real ingest shape (section_path meta on each block)."""
        with store.tx() as conn:
            ref = store.insert_ref(
                kind="oracle",
                slug=slug,
                title=title,
                meta={},
                conn=conn,
            )
            # 1-indexed positions match the production oracle ingest
            # path (see ``ingest_oracles.ingest_paper``) so I-Ching
            # ``iching~49`` resolves to Hexagram 49 verbatim.
            inserts = [
                ChunkInsert(
                    ord=i + 1,
                    text=body,
                    meta={"section_path": [entry_title]},
                )
                for i, (entry_title, body) in enumerate(entries)
            ]
            store.chunks.insert_chunks(ref.id, inserts, conn=conn)
        return ref.id

    def test_multi_entry_get_returns_one_random(self, oracle: OracleHandler) -> None:
        """Default ``get(id=<slug>)`` on a multi-entry oracle returns
        exactly ONE entry — not the whole catalog. The entry is chosen
        at random; over many draws each entry appears with roughly
        equal probability."""
        self._seed_multi_oracle(
            oracle.store,
            slug="engineering",
            title="Engineering",
            entries=[
                ("Knuth's law", "Don't tune what isn't slow."),
                ("Chesterton's fence", "Don't remove a fence blindly."),
                ("Postel's law", "Be conservative in what you send."),
            ],
        )
        # 20 draws — with 3 entries, seeing only one value is p ≈ 3e-9.
        seen: set[str] = set()
        for _ in range(20):
            out = oracle.get(id="engineering")
            body = out.body
            # Exactly one entry's body text appears.
            hits = [
                body_frag
                for body_frag in (
                    "Don't tune what isn't slow.",
                    "Don't remove a fence blindly.",
                    "Be conservative in what you send.",
                )
                if body_frag in body
            ]
            assert len(hits) == 1, f"multi-hit body: {body!r}"
            seen.add(hits[0])
        # Randomness check: with 3 entries × 20 draws, we should
        # have seen at least 2 distinct entries.
        assert len(seen) >= 2

    def test_get_selector_returns_specific_entry(self, oracle: OracleHandler) -> None:
        """``get(id='<slug>~N')`` returns entry N deterministically.

        Positions are 1-indexed at ingest, so the second entry
        addresses as ``~2``. (Matches I-Ching hexagram numbering;
        see ``precis-oracle-help``.)
        """
        self._seed_multi_oracle(
            oracle.store,
            slug="eng",
            title="Engineering",
            entries=[
                ("Knuth's law", "Don't tune what isn't slow."),
                ("Chesterton's fence", "Don't remove a fence blindly."),
            ],
        )
        out = oracle.get(id="eng~2")
        assert "Chesterton's fence" in out.body
        assert "Don't remove a fence blindly." in out.body
        assert "Don't tune what isn't slow." not in out.body
        # Handle form in body.
        assert "oracle eng~2" in out.body

    def test_get_selector_out_of_range_raises(self, oracle: OracleHandler) -> None:
        self._seed_multi_oracle(
            oracle.store,
            slug="eng",
            title="Engineering",
            entries=[("a", "A body"), ("b", "B body")],
        )
        with pytest.raises(NotFound, match="no entry at position 99"):
            oracle.get(id="eng~99")

    def test_get_selector_non_integer_raises(self, oracle: OracleHandler) -> None:
        from precis.errors import BadInput

        self._seed_multi_oracle(
            oracle.store,
            slug="eng",
            title="Engineering",
            entries=[("a", "A body"), ("b", "B body")],
        )
        with pytest.raises(BadInput, match="integer entry position"):
            oracle.get(id="eng~not-a-number")

    def test_get_view_index_lists_entries(self, oracle: OracleHandler) -> None:
        """``view='index'`` (or ``id='<slug>/index'``) returns a
        numbered catalog of entry handles with title + first-line
        preview. The preview is clipped so the index stays bounded
        even with 60+ entries (iching)."""
        long_body = (
            "This is the first line of a longer entry that continues "
            "across several paragraphs with elaboration and examples.\n"
            "\nBackground details go here, far beyond what the index "
            "should show."
        )
        self._seed_multi_oracle(
            oracle.store,
            slug="eng",
            title="Engineering",
            entries=[
                ("Knuth's law", long_body),
                ("Chesterton's fence", "Don't remove a fence blindly."),
            ],
        )
        out = oracle.get(id="eng", view="index")
        # Both entry titles surface.
        assert "Knuth's law" in out.body
        assert "Chesterton's fence" in out.body
        assert "2 entries" in out.body
        # Handle hints are present (1-indexed).
        assert "eng~1" in out.body
        assert "eng~2" in out.body
        # First-line preview appears; background text does NOT.
        assert "first line of a longer entry" in out.body
        assert "Background details" not in out.body, (
            "index must clip to the first line — caller fetches "
            "~N to read the full body"
        )

    def test_get_view_index_path_form_equivalent(self, oracle: OracleHandler) -> None:
        """``id='<slug>/index'`` is equivalent to ``view='index'``."""
        self._seed_multi_oracle(
            oracle.store,
            slug="eng",
            title="Engineering",
            entries=[("a", "A body"), ("b", "B body")],
        )
        a = oracle.get(id="eng", view="index")
        b = oracle.get(id="eng/index")
        assert a.body == b.body

    def test_get_view_conflict_raises(self, oracle: OracleHandler) -> None:
        from precis.errors import BadInput

        self._seed_multi_oracle(
            oracle.store,
            slug="eng",
            title="Engineering",
            entries=[("a", "A body")],
        )
        with pytest.raises(BadInput, match="conflicts with view="):
            oracle.get(id="eng/index", view="nonexistent")

    def test_single_block_oracle_renders_verbatim(self, oracle: OracleHandler) -> None:
        """Single-block oracles (short rubrics, pinpoint prompts) don't
        shuffle — there's only one entry to return. Pinning this so
        the random path is truly a multi-entry affordance."""
        self._seed_oracle(
            oracle.store,
            slug="rubric-x",
            title="Short rubric",
            body_text="Always cite the source.",
        )
        out = oracle.get(id="rubric-x")
        assert "Always cite the source." in out.body


# ── ConversationHandler ────────────────────────────────────────────


class TestConversation:
    @pytest.fixture
    def conv(self, hub: Hub) -> ConversationHandler:
        return ConversationHandler(hub=hub)

    def _seed_conv(self, store: Store, slug: str, title: str, turns: list[str]) -> int:
        with store.tx() as conn:
            ref = store.insert_ref(
                kind="conv",
                slug=slug,
                title=title,
                meta={"participants": ["agent", "user"]},
                conn=conn,
            )
            store.chunks.insert_chunks(
                ref.id,
                [ChunkInsert(ord=i, text=t) for i, t in enumerate(turns)],
                conn=conn,
            )
        return ref.id

    def test_overview_lists_turn_count(self, conv: ConversationHandler) -> None:
        self._seed_conv(conv.store, "thread-1", "About auth", ["hi", "hello"])
        out = conv.get(id="thread-1")
        assert record_handle(conv.store, "thread-1", kind="conv") in out.body
        assert "2 turns" in out.body
        assert "participants" in out.body

    def test_transcript_view(self, conv: ConversationHandler) -> None:
        self._seed_conv(
            conv.store,
            "thread-1",
            "About auth",
            ["how do I auth?", "use OAuth"],
        )
        out = conv.get(id="thread-1/transcript")
        assert "## turn ~0" in out.body
        assert "## turn ~1" in out.body
        assert "how do I auth" in out.body
        assert "use OAuth" in out.body

    def test_proactive_turn_marked_in_recent_and_digest(
        self, conv: ConversationHandler
    ) -> None:
        # A scheduled briefing captured as an asa turn must read as
        # scheduled content, not a live reply, in both renderings —
        # else asa loses the provenance and denies her own briefing
        # (gripe #47321).
        conv.put(
            kind="conv",
            id="thread-b",
            text="Morning briefing: the Bayeux Tapestry had 9-hour ticket queues.",
            author="asa",
            msg_id="brief-1",
            meta={"proactive": True},
        )
        conv.put(
            kind="conv",
            id="thread-b",
            text="Did I really say that about the tapestry?",
            author="reto",
            msg_id="u-1",
        )
        recent = conv.get(id="thread-b", recent=5)
        assert "[asa · briefing]" in recent.body
        assert "[reto]" in recent.body
        # And the keyword digest keeps the marker (skip nothing so the
        # briefing turn lands in the digest window).
        digest = conv.get(id="thread-b", digest=5)
        assert "[asa · briefing]" in digest.body

    def test_single_turn(self, conv: ConversationHandler) -> None:
        self._seed_conv(conv.store, "thread-1", "x", ["alpha", "beta", "gamma"])
        out = conv.get(id="thread-1~1")
        assert (
            f"{chunk_handle(conv.store, 'thread-1', kind='conv', ord=1)} ~1" in out.body
        )
        assert "beta" in out.body
        assert "alpha" not in out.body
        assert "gamma" not in out.body

    def test_missing_turn_404s(self, conv: ConversationHandler) -> None:
        self._seed_conv(conv.store, "t", "x", ["one"])
        with pytest.raises(NotFound, match="no turn at"):
            conv.get(id="t~99")

    def test_list_view(self, conv: ConversationHandler) -> None:
        self._seed_conv(conv.store, "a", "thread A", ["x"])
        self._seed_conv(conv.store, "b", "thread B", ["y"])
        out = conv.get()
        # Headline pluralisation auto-resolves to ``2 conversations``
        # (MCP critic MINOR-C 2026-05-02).
        assert "2 conversations" in out.body

    # ── put (chat-bridge capture-on-write) ──────────────────────────

    def test_put_creates_ref_and_first_turn(self, conv: ConversationHandler) -> None:
        out = conv.put(
            id="discord/g/c/t",
            text="hi there",
            author="alice",
            msg_id="m1",
            title="kickoff",
            ref_meta={"platform": "discord", "channel_id": "c"},
        )
        assert "created + appended" in out.body
        assert chunk_handle(conv.store, "discord/g/c/t", kind="conv", ord=0) in out.body
        ref = conv.store.get_ref(kind="conv", id="discord/g/c/t")
        assert ref is not None
        assert ref.title == "kickoff"
        assert ref.meta.get("platform") == "discord"
        blocks = conv.store.chunks.list_chunks_for_ref(ref.id)
        assert len(blocks) == 1
        assert blocks[0].text == "hi there"
        assert blocks[0].meta.get("author") == "alice"
        assert blocks[0].meta.get("msg_id") == "m1"

    def test_put_appends_subsequent_turns(self, conv: ConversationHandler) -> None:
        conv.put(id="t1", text="one", author="alice", msg_id="m1")
        conv.put(id="t1", text="two", author="bob", msg_id="m2")
        conv.put(id="t1", text="three", author="alice", msg_id="m3")
        ref = conv.store.get_ref(kind="conv", id="t1")
        assert ref is not None
        blocks = conv.store.chunks.list_chunks_for_ref(ref.id)
        assert [b.text for b in blocks] == ["one", "two", "three"]
        assert [b.ord for b in blocks] == [0, 1, 2]

    def test_put_is_idempotent_on_msg_id(self, conv: ConversationHandler) -> None:
        conv.put(id="t1", text="one", author="alice", msg_id="m1")
        out = conv.put(id="t1", text="one (replay)", author="alice", msg_id="m1")
        assert "already captured" in out.body
        ref = conv.store.get_ref(kind="conv", id="t1")
        assert ref is not None
        blocks = conv.store.chunks.list_chunks_for_ref(ref.id)
        # No duplicate. Replay text is ignored.
        assert len(blocks) == 1
        assert blocks[0].text == "one"

    def test_put_without_msg_id_just_appends(self, conv: ConversationHandler) -> None:
        conv.put(id="t1", text="one", author="alice")
        conv.put(id="t1", text="two", author="bob")
        ref = conv.store.get_ref(kind="conv", id="t1")
        assert ref is not None
        blocks = conv.store.chunks.list_chunks_for_ref(ref.id)
        assert len(blocks) == 2
        # No msg_id idempotency key on either block.
        assert "msg_id" not in (blocks[0].meta or {})

    def test_put_rejects_missing_id_or_text(self, conv: ConversationHandler) -> None:
        with pytest.raises(BadInput, match="requires id"):
            conv.put(text="hi")
        with pytest.raises(BadInput, match="requires text"):
            conv.put(id="t1")
        with pytest.raises(BadInput, match="requires text"):
            conv.put(id="t1", text="   ")  # whitespace-only rejected


# ── PresentationHandler ────────────────────────────────────────────


class TestPresentation:
    """`pres` is for slide decks + unpublished writeups (migration
    0008). Slug-addressed, one block per slide (or paragraph for
    writeups). Block ``chunk_kind`` defaults to ``pres_slide``."""

    @pytest.fixture
    def pres(self, hub: Hub) -> PresentationHandler:
        return PresentationHandler(hub=hub)

    def test_put_creates_deck_and_first_slide(self, pres: PresentationHandler) -> None:
        out = pres.put(
            id="2026-06-talk-foo",
            text="Title slide",
            pos=0,
            title="Talk Foo",
            subtype="slides",
            ref_meta={"venue": "demo day", "date": "2026-06-04"},
        )
        assert "created + appended" in out.body
        assert (
            chunk_handle(pres.store, "2026-06-talk-foo", kind="pres", ord=0) in out.body
        )
        assert "subtype='slides'" in out.body
        ref = pres.store.get_ref(kind="pres", id="2026-06-talk-foo")
        assert ref is not None
        assert ref.title == "Talk Foo"
        assert ref.meta.get("venue") == "demo day"
        blocks = pres.store.chunks.list_chunks_for_ref(ref.id)
        assert len(blocks) == 1
        assert blocks[0].text == "Title slide"
        assert blocks[0].chunk_kind == "pres_slide"

    def test_put_appends_in_order_without_pos(self, pres: PresentationHandler) -> None:
        pres.put(id="d", text="slide 0")
        pres.put(id="d", text="slide 1")
        pres.put(id="d", text="slide 2")
        ref = pres.store.get_ref(kind="pres", id="d")
        assert ref is not None
        blocks = pres.store.chunks.list_chunks_for_ref(ref.id)
        assert [b.text for b in blocks] == ["slide 0", "slide 1", "slide 2"]
        assert [b.ord for b in blocks] == [0, 1, 2]

    def test_put_overwrites_at_explicit_pos(self, pres: PresentationHandler) -> None:
        pres.put(id="d", text="original slide 0", pos=0)
        pres.put(id="d", text="original slide 1", pos=1)
        out = pres.put(id="d", text="fixed slide 0", pos=0)
        assert "overwrote" in out.body
        ref = pres.store.get_ref(kind="pres", id="d")
        assert ref is not None
        blocks = pres.store.chunks.list_chunks_for_ref(ref.id)
        assert [b.ord for b in blocks] == [0, 1]
        # Block 0 holds the new text; block 1 untouched.
        by_pos = {b.ord: b.text for b in blocks}
        assert by_pos[0] == "fixed slide 0"
        assert by_pos[1] == "original slide 1"

    def test_put_writeup_uses_paragraph_chunk_kind(
        self, pres: PresentationHandler
    ) -> None:
        pres.put(
            id="postmortem",
            text="The cluster went down at 03:14.",
            chunk_kind="paragraph",
            subtype="writeup",
            title="Cluster postmortem",
        )
        ref = pres.store.get_ref(kind="pres", id="postmortem")
        assert ref is not None
        blocks = pres.store.chunks.list_chunks_for_ref(ref.id)
        assert blocks[0].chunk_kind == "paragraph"

    def test_get_overview_lists_block_count(self, pres: PresentationHandler) -> None:
        pres.put(
            id="d",
            text="s0",
            title="Deck",
            ref_meta={"venue": "demo day", "date": "2026-06-04"},
        )
        pres.put(id="d", text="s1")
        out = pres.get(id="d")
        assert "d" in out.body
        assert "Deck" in out.body
        assert "2 blocks" in out.body
        assert "venue" in out.body

    def test_get_full_renders_all_blocks_labelled(
        self, pres: PresentationHandler
    ) -> None:
        pres.put(id="d", text="alpha", title="x")
        pres.put(id="d", text="beta")
        out = pres.get(id="d/full")
        assert "## slide ~0" in out.body
        assert "## slide ~1" in out.body
        assert "alpha" in out.body
        assert "beta" in out.body

    def test_get_single_block(self, pres: PresentationHandler) -> None:
        pres.put(id="d", text="alpha", title="x")
        pres.put(id="d", text="beta")
        pres.put(id="d", text="gamma")
        out = pres.get(id="d~1")
        assert (
            f"{chunk_handle(pres.store, 'd', kind='pres', ord=1)} ~1 (slide)"
            in out.body
        )
        assert "beta" in out.body
        assert "alpha" not in out.body

    def test_missing_block_404s(self, pres: PresentationHandler) -> None:
        pres.put(id="d", text="one", title="x")
        with pytest.raises(NotFound, match="no block at"):
            pres.get(id="d~99")

    def test_put_rejects_missing_id_or_text(self, pres: PresentationHandler) -> None:
        with pytest.raises(BadInput, match="requires id"):
            pres.put(text="hi")
        with pytest.raises(BadInput, match="requires text"):
            pres.put(id="d")

    def test_list_view(self, pres: PresentationHandler) -> None:
        pres.put(id="a", text="hi", title="deck A")
        pres.put(id="b", text="hi", title="deck B")
        out = pres.get()
        assert "2 presentations" in out.body
