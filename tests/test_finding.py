"""Contract tests for :class:`precis.handlers.finding.FindingHandler`.

Exercises the C3 surface: put / get / cite plus the deterministic
pub_id collapse on repeat puts. The chase worker (C5) lives in a
separate test file.
"""

from __future__ import annotations

import re
from typing import Any, cast

import pytest
from psycopg.errors import DeadlockDetected, LockNotAvailable

from precis.dispatch import Hub
from precis.errors import BadInput, Gone, NotFound, Unsupported, Upstream
from precis.handlers.finding import FindingHandler
from precis.identity import make_finding_paper_id, make_pub_id
from precis.mcpd.verbcall import render_verb
from precis.store import Store
from precis.taproot import hub as taproot_hub
from precis.taproot.canon import CanonicalClaim
from precis.taproot.hub import mint_hub
from precis.utils import db_retry
from tests.conftest import denonce


def _search(pattern: str, text: str) -> re.Match[str]:
    """``re.search`` narrowed for tests — asserts the pattern actually hit."""
    m = re.search(pattern, text)
    assert m is not None, f"pattern {pattern!r} not found in {text!r}"
    return m


def _make_handler(store):
    """Build a FindingHandler bound to a fresh store."""
    return FindingHandler(hub=Hub(store=store))


def test_retired_finding_bare_read_is_tombstone(store: Store) -> None:
    """gr702041: stale ids remain readable without reviving their claims."""
    h = _make_handler(store)
    ref = store.insert_ref(kind="finding", slug=None, title="Retired claim", meta={})
    h.delete(id=ref.id)
    body = h.get(id=ref.id).body
    assert "[soft-deleted, read-only]" in body
    assert "title: Retired claim" in body
    assert "last status: (none)" in body
    assert "not live evidence" in body
    assert 'search {"t": "finding", "q": "Retired claim"}' in body
    assert store.get_ref(kind="finding", id=ref.id) is None
    with pytest.raises(Gone):
        h.get(id=ref.id, view="evidence")
    with pytest.raises(Gone):
        h.tag(id=ref.id, add=["STATUS:established"])
    with pytest.raises(NotFound):
        h.get(id=99999999)


def _seed_paper(store, *, cite_key: str = "miller23a") -> int:
    """Insert a minimal paper ref + cite_key identifier + one body chunk.

    Returns the ref_id. The chunk sits at ord=0 so a chunk-level
    ``cited_in='<cite_key>~0'`` resolves cleanly.
    """
    from precis.store.types import ChunkInsert

    ref = store.insert_ref(
        kind="paper",
        slug=cite_key,
        title=f"Test paper {cite_key}",
        meta={},
    )
    store.chunks.insert_chunks(
        ref.id,
        [ChunkInsert(ord=0, text=f"Body chunk of {cite_key}.", meta={})],
    )
    return ref.id


def _seed_memory(store, *, text: str = "a research note") -> int:
    """Insert a minimal memory ref — a provenance= target for acquisition
    mode (a numeric kind, addressed as ``memory:<id>``)."""
    from precis.store.types import ChunkInsert

    ref = store.insert_ref(kind="memory", slug=None, title=text[:80], meta={})
    store.chunks.insert_chunks(ref.id, [ChunkInsert(ord=0, text=text, meta={})])
    return ref.id


def _seed_patent(store, *, slug: str = "us20260057250a1") -> tuple[int, int]:
    """Insert a minimal patent ref + one claim chunk at ord=0.

    Returns ``(ref_id, chunk_id)`` — ``f"pk{chunk_id}"`` is the universal
    chunk handle ``search(kind='patent')``/``get`` hand back.
    """
    from precis.store.types import ChunkInsert

    ref = store.insert_ref(
        kind="patent",
        slug=slug,
        title=f"Test patent {slug}",
        meta={},
    )
    store.chunks.insert_chunks(
        ref.id,
        [ChunkInsert(ord=0, text=f"Claim 1 of {slug}.", meta={})],
    )
    chunk = store.chunks.get_chunk(ref.id, pos=0)
    assert chunk is not None
    return ref.id, chunk.id


# ── put validation ──────────────────────────────────────────────────


class TestPutValidation:
    def test_id_rejected(self, store) -> None:
        h = _make_handler(store)
        with pytest.raises(BadInput) as exc:
            h.put(id=5, title="t", body="b", cited_in="x")
        assert "not supported" in str(exc.value)

    def test_requires_title(self, store) -> None:
        h = _make_handler(store)
        with pytest.raises(BadInput) as exc:
            h.put(title=None, body="b", cited_in="x")
        assert "title" in str(exc.value)

    def test_requires_body(self, store) -> None:
        h = _make_handler(store)
        with pytest.raises(BadInput) as exc:
            h.put(title="t", body=None, cited_in="x")
        assert "body" in str(exc.value)

    def test_text_aliases_body(self, store) -> None:
        """Callers that habitually pass text= get the same behaviour."""
        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(title="t", text="body via text=", cited_in="miller23a")
        assert "created finding id=" in resp.body

    def test_requires_cited_in(self, store) -> None:
        h = _make_handler(store)
        with pytest.raises(BadInput) as exc:
            h.put(title="t", body="b", cited_in=None)
        assert "cited_in" in str(exc.value)

    def test_only_cited_in_missing_gets_spin_breaker_hint(self, store) -> None:
        """A claim (title+body) with no cited_in is the turn-eating spin
        signature — the agent has no source handle and re-submits the same
        finding every turn. The recovery hint must tell it what to do when
        it has nothing to cite, not just repeat the happy-path example."""
        h = _make_handler(store)
        with pytest.raises(BadInput) as exc:
            h.put(title="a real claim", body="claim + setup prose", cited_in=None)
        hint = str(exc.value.next)
        assert "do NOT resubmit" in hint or "do not resubmit" in hint.lower()
        # points at the real recovery paths, not the generic example
        assert 'search {"t": "paper"' in hint
        assert "not a finding" in hint.lower()

    def test_reports_all_missing_required_at_once(self, store) -> None:
        """An under-specified put names every missing field in one error
        — not one-per-call, which made the agent round-trip (and burn
        plan_tick turns) fixing them serially."""
        h = _make_handler(store)
        with pytest.raises(BadInput) as exc:
            h.put()  # nothing supplied
        msg = str(exc.value)
        assert "title" in msg and "body" in msg and "cited_in" in msg

    def test_cited_in_hint_probes_with_the_callers_claim(self, store) -> None:
        """gr518635: the spin-breaker hint must be a copyable call with
        the caller's own values — a ``search(kind='paper', q=...)``
        carrying their claim words — not another generic template the
        agent re-fails on (8 identical retries in prod)."""
        h = _make_handler(store)
        with pytest.raises(BadInput) as exc:
            h.put(
                title="amine loading raises CO2 capture in UiO-66",
                body="claim + setup prose",
                cited_in=None,
            )
        nxt = exc.value.next
        assert isinstance(nxt, list), nxt
        hint = "\n".join(nxt)
        assert 'search {"t": "paper", "q": "amine loading raises CO2' in hint
        assert "cited_in='pc42'" in hint  # what the search handle plugs into

    def test_scope_must_be_dict(self, store) -> None:
        _seed_paper(store)
        h = _make_handler(store)
        with pytest.raises(BadInput) as exc:
            h.put(title="t", body="b", scope="not-a-dict", cited_in="miller23a")
        assert "dict" in str(exc.value)

    def test_unknown_cited_in_rejected(self, store) -> None:
        h = _make_handler(store)
        # The handler delegates to parse_link_target, which raises
        # NotFound when the referenced ref doesn't exist. Either
        # BadInput (syntax) or NotFound (target missing) is a
        # legitimate rejection for "cited_in target doesn't exist"
        # — the caller gets a clear error either way.
        from precis.errors import NotFound

        with pytest.raises((BadInput, NotFound)):
            h.put(title="t", body="b", cited_in="does-not-exist")

    def test_nonexistent_chunk_handle_is_clean_notfound(self, store) -> None:
        """gr250037 (c): ``cited_in`` naming a real paper but a chunk
        position that doesn't exist rejects with a clean ``NotFound``
        naming the handle — resolved by ``parse_link_target`` before
        any DB write, so it can never surface as a raw
        ``ForeignKeyViolation``."""
        from precis.errors import NotFound

        _seed_paper(store, cite_key="miller23a")
        h = _make_handler(store)
        with pytest.raises(NotFound, match="miller23a~999"):
            h.put(title="t", body="b", cited_in="miller23a~999")


# ── put happy path ──────────────────────────────────────────────────


class TestPutHappy:
    def test_meta_rides_into_the_minted_ref(self, store) -> None:
        # gr506767: the machine-writer admission annotation merges into
        # the minted ref's meta under the handler's own keys.
        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(
            title="meta probe",
            body="claim body",
            cited_in="miller23a~0",
            meta={"model": "test-model", "run_id": "r1", "why": "probe"},
        )
        ref_id = int(_search(r"id=(\d+)", resp.body).group(1))
        meta = store.get_ref(kind="finding", id=ref_id).meta or {}
        assert meta["model"] == "test-model"
        assert meta["run_id"] == "r1"
        assert meta["scope"] == {} and "pub_id" in meta

    def test_meta_non_dict_is_refused(self, store) -> None:
        h = _make_handler(store)
        with pytest.raises(BadInput, match="meta= must be a dict"):
            h.put(
                title="t",
                body="b",
                cited_in="miller23a~0",
                meta=cast(Any, "not-a-dict"),
            )

    def test_over_long_title_is_cut_and_kept_in_body(self, store) -> None:
        # gr538410 (Reto's gripe-title ruling — silently cut, put it
        # inside): a title over FINDING_TITLE_MAX (80) is cut at a word
        # boundary — a plain finding has no title-edit door, so an
        # uncapped title could never be fixed — and the full original
        # is kept at the top of the body.
        from precis.handlers._finding_common import (
            FINDING_TITLE_MAX,
            cap_finding_title,
        )

        _seed_paper(store)
        h = _make_handler(store)
        long_title = (
            "gate-bias 2.4 kV applied for 30 s on Si/SiO2 MOSCAPs "
            "with a Cu top contact under N2 ambient"
        )
        assert len(long_title) > FINDING_TITLE_MAX
        resp = h.put(title=long_title, body="claim body", cited_in="miller23a~0")
        ref_id = int(_search(r"id=(\d+)", resp.body).group(1))

        ref = store.get_ref(kind="finding", id=ref_id)
        assert ref is not None
        assert len(ref.title) <= FINDING_TITLE_MAX
        # Cut at a word boundary: the stored title is a prefix of the
        # original that ends on a word (the next char is a space) —
        # and the ack echoes the cut title, not the original.
        assert long_title.startswith(ref.title)
        assert long_title[len(ref.title)] == " " or ref.title.split()[-1] not in (
            "a",
            "the",
            "with",
            "on",
            "under",
            "for",
        )
        assert f"title: {ref.title}" in resp.body
        assert long_title not in resp.body

        # The full original text leads the stored body chunk.
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT text FROM chunks "
                "WHERE ref_id = %s AND chunk_kind = 'finding_body'",
                (ref_id,),
            ).fetchone()
        assert row is not None
        assert row[0].startswith(long_title)

        # The cap is deterministic — a repeat put collapses on pub_id.
        again = h.put(title=long_title, body="claim body", cited_in="miller23a~0")
        assert "existing finding" in again.body

        # A body that already leads with the title isn't duplicated.
        capped, body = cap_finding_title(long_title, f"{long_title}\n\ndetails")
        assert body.count(long_title) == 1
        assert len(capped) <= FINDING_TITLE_MAX

    def test_creates_ref_chunk_link_and_status(self, store) -> None:
        paper_id = _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(
            title="gate-bias 2.4 kV / 30 s on Si/SiO2",
            body="2.4 kV held for 30 s on Si/SiO2 MOSCAPs (Cu, N2).",
            scope={"electrode": "Cu", "ambient": "N2"},
            cited_in="miller23a~0",
        )
        m = re.search(r"id=(\d+) pub_id=(\w+)", resp.body)
        assert m, f"create-ack missing id/pub_id; got {resp.body!r}"
        ref_id = int(m.group(1))
        pub_id = m.group(2)

        # Ref row landed with the expected shape.
        ref = store.get_ref(kind="finding", id=ref_id)
        assert ref is not None
        assert ref.title == "gate-bias 2.4 kV / 30 s on Si/SiO2"
        meta = ref.meta or {}
        assert meta["scope"] == {"electrode": "Cu", "ambient": "N2"}
        assert meta["pub_id"] == pub_id
        assert meta["paper_id"].startswith("finding:")
        # Chain starts with one entry pointing at the cited frontier.
        chain = meta["chain"]
        assert len(chain) == 1
        assert chain[0]["ref_id"] == paper_id
        assert chain[0]["ord"] == 0

        # pub_id row in ref_identifiers (the dedup linchpin).
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT id_value FROM ref_identifiers "
                "WHERE id_kind = 'pub_id' AND ref_id = %s",
                (ref_id,),
            ).fetchone()
        assert row is not None and row[0] == pub_id

        # finding_body chunk at ord=0.
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT text, chunk_kind FROM chunks WHERE ref_id = %s ORDER BY ord",
                (ref_id,),
            ).fetchone()
        assert row is not None
        assert row[0] == "2.4 kV held for 30 s on Si/SiO2 MOSCAPs (Cu, N2)."
        assert row[1] == "finding_body"

        # derived-from link to the paper chunk.
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT dst_ref_id, relation FROM links WHERE src_ref_id = %s",
                (ref_id,),
            ).fetchone()
        assert row is not None
        assert row[0] == paper_id
        assert row[1] == "derived-from"

        # STATUS:tracing tag.
        tags = store.tags_for(ref_id)
        statuses = [str(t) for t in tags if str(t).startswith("STATUS:")]
        assert statuses == ["STATUS:tracing"]

    def test_pub_id_matches_deterministic_formula(self, store) -> None:
        """The handler's pub_id agrees with make_pub_id(make_finding_paper_id(...))."""
        _seed_paper(store, cite_key="fischer13")
        h = _make_handler(store)
        body = "2.4 kV held for 30 s"
        scope = {"electrode": "Cu"}
        resp = h.put(title="t", body=body, scope=scope, cited_in="fischer13")
        pub_id = _search(r"pub_id=(\w+)", resp.body).group(1)

        expected_paper_id = make_finding_paper_id(body, scope, "fischer13")
        expected_pub_id = make_pub_id(expected_paper_id)
        assert pub_id == expected_pub_id


# ── cited_in handle grammar (gr538201 / gr538204 / gr538307) ────────


class TestCitedInHandles:
    """A bare universal handle in ``cited_in=`` resolves whatever kind
    its code names — a ``pk<id>`` patent chunk handle lands the
    ``derived-from`` edge on the patent chunk exactly the way ``pc<id>``
    does for a paper (previously the bare token was force-prefixed to
    ``paper:`` and rejected)."""

    def test_patent_chunk_handle_at_dispatch(self, store, runtime_with_store) -> None:
        patent_ref_id, chunk_id = _seed_patent(store)
        body = runtime_with_store.dispatch(
            "put",
            {
                "kind": "finding",
                "title": "the claimed alloy resists creep",
                "body": "claim prose read in the patent's claim 1",
                "cited_in": f"pk{chunk_id}",
            },
        )
        assert "[error" not in body, body
        fid = int(_search(r"id=(\d+)", body).group(1))
        links = store.links_for(fid, direction="out", relation="derived-from")
        assert any(
            lk.dst_ref_id == patent_ref_id and lk.dst_chunk_id == chunk_id
            for lk in links
        ), links

    def test_patent_docdb_selector_form(self, store) -> None:
        """``patent:<docdb>~<ord>`` — the explicit-prefix form — grounds
        at the same chunk (it never went through the ``paper:`` default)."""
        patent_ref_id, chunk_id = _seed_patent(store, slug="ep1234567b1")
        h = _make_handler(store)
        resp = h.put(
            title="t",
            body="claim prose",
            cited_in="patent:ep1234567b1~0",
        )
        fid = int(_search(r"id=(\d+)", resp.body).group(1))
        links = store.links_for(fid, direction="out", relation="derived-from")
        assert any(
            lk.dst_ref_id == patent_ref_id and lk.dst_chunk_id == chunk_id
            for lk in links
        ), links

    def test_paper_chunk_handle_grounds_at_the_chunk(self, store) -> None:
        """``pc<id>`` is chunk-precise, not ref-level: the universal
        handle's ``chunk_ord`` must reach the ``derived-from`` edge."""
        paper_ref_id = _seed_paper(store)
        chunk = store.chunks.get_chunk(paper_ref_id, pos=0)
        assert chunk is not None
        h = _make_handler(store)
        resp = h.put(title="t", body="claim prose", cited_in=f"pc{chunk.id}")
        fid = int(_search(r"id=(\d+)", resp.body).group(1))
        links = store.links_for(fid, direction="out", relation="derived-from")
        assert any(
            lk.dst_ref_id == paper_ref_id and lk.dst_chunk_id == chunk.id
            for lk in links
        ), links

    def test_dead_patent_chunk_handle_is_clean_notfound(self, store) -> None:
        """A well-formed ``pk`` handle with no live chunk behind it
        rejects as a clean NotFound, not a paper-kind confusion."""
        from precis.errors import NotFound

        _seed_patent(store)
        h = _make_handler(store)
        with pytest.raises(NotFound):
            h.put(title="t", body="claim prose", cited_in="pk999999999")


# ── parent_id wiring (lit-hunt auto_check linchpin) ─────────────────


def _finding_parent_id(store, ref_id: int) -> int | None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT parent_id FROM refs WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    return None if row is None else row[0]


class TestParentWiring:
    """A finding minted inside a literature-hunt tick MUST be parented on
    the lit-hunt todo, or the ``all_child_findings_resolved`` auto_check
    (which walks ``parent_id = <todo> AND kind='finding'``) never sees it
    and the hunt re-ticks forever. Mirrors TodoHandler's env auto-inject."""

    def _seed_todo(self, store) -> int:
        ref = store.insert_ref(kind="todo", slug=None, title="Lit hunt", meta={})
        return ref.id

    def test_explicit_parent_id_is_honoured(self, store) -> None:
        _seed_paper(store)
        todo_id = self._seed_todo(store)
        h = _make_handler(store)
        resp = h.put(title="t", body="b", cited_in="miller23a", parent_id=todo_id)
        fid = int(_search(r"id=(\d+)", resp.body).group(1))
        assert _finding_parent_id(store, fid) == todo_id

    def test_parent_auto_injected_from_current_todo_env(
        self, store, monkeypatch
    ) -> None:
        _seed_paper(store)
        todo_id = self._seed_todo(store)
        monkeypatch.setenv("PRECIS_CURRENT_TODO", str(todo_id))
        h = _make_handler(store)
        resp = h.put(title="t", body="b", cited_in="miller23a")
        fid = int(_search(r"id=(\d+)", resp.body).group(1))
        assert _finding_parent_id(store, fid) == todo_id

    def test_no_env_no_parent_lands_as_root(self, store, monkeypatch) -> None:
        monkeypatch.delenv("PRECIS_CURRENT_TODO", raising=False)
        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(title="t", body="b", cited_in="miller23a")
        fid = int(_search(r"id=(\d+)", resp.body).group(1))
        assert _finding_parent_id(store, fid) is None

    def test_non_integer_parent_id_rejected(self, store) -> None:
        h = _make_handler(store)
        with pytest.raises(BadInput) as exc:
            h.put(title="t", body="b", cited_in="miller23a", parent_id="nope")
        assert "parent_id" in str(exc.value)


# ── pub_id collision → idempotent put ───────────────────────────────


class TestDedupOnPubId:
    def test_repeat_put_returns_existing_id(self, store) -> None:
        _seed_paper(store)
        h = _make_handler(store)
        kwargs = dict(
            title="claim",
            body="2.4 kV held for 30 s on Si/SiO2",
            scope={"electrode": "Cu", "ambient": "N2"},
            cited_in="miller23a",
        )
        first = h.put(**kwargs)
        second = h.put(**kwargs)

        first_id = int(_search(r"id=(\d+)", first.body).group(1))
        second_id = int(_search(r"id=(\d+)", second.body).group(1))
        assert first_id == second_id
        assert "existing finding" in second.body
        assert "deterministic put" in second.body

    def test_different_scope_creates_distinct_finding(self, store) -> None:
        """The load-bearing case: alternate setups → distinct findings."""
        _seed_paper(store)
        h = _make_handler(store)
        cu = h.put(
            title="t",
            body="2.4 kV held for 30 s",
            scope={"electrode": "Cu"},
            cited_in="miller23a",
        )
        ag = h.put(
            title="t",
            body="2.4 kV held for 30 s",
            scope={"electrode": "Ag"},
            cited_in="miller23a",
        )
        cu_id = int(_search(r"id=(\d+)", cu.body).group(1))
        ag_id = int(_search(r"id=(\d+)", ag.body).group(1))
        assert cu_id != ag_id


# ── cite is explicitly unsupported ──────────────────────────────────


class TestCiteRejected:
    def test_cite_raises_unsupported(self, store) -> None:
        h = _make_handler(store)
        with pytest.raises(Unsupported) as exc:
            h.cite(id=1)
        # Primary message names the kind; the "precis resolve"
        # recovery hint rides on exc.value.next (separate attribute
        # on the error envelope).
        assert "finding" in str(exc.value)
        next_hint = getattr(exc.value, "next", "") or ""
        assert "precis resolve" in next_hint


# ── get round-trip ──────────────────────────────────────────────────


class TestRoundTrip:
    def test_get_renders_tracing_finding(self, store) -> None:
        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(
            title="t",
            body="claim body",
            scope={"electrode": "Cu"},
            cited_in="miller23a",
        )
        ref_id = int(_search(r"id=(\d+)", resp.body).group(1))
        out = h.get(id=ref_id)
        body = out.body
        assert f"finding {ref_id}" in body
        assert "title: t" in body
        assert "claim body" in body
        assert "electrode: Cu" in body
        assert "STATUS:tracing" in body
        # No primary yet → "chain (in flight" section.
        assert "in flight" in body

    def test_get_renders_established_finding_begat_chain(self, store) -> None:
        """Simulate post-chase state: meta has primary + via cite_keys."""
        _seed_paper(store, cite_key="fischer13")
        _seed_paper(store, cite_key="miller23a")
        h = _make_handler(store)
        resp = h.put(
            title="t",
            body="claim body",
            scope={"electrode": "Cu"},
            cited_in="miller23a",
        )
        ref_id = int(_search(r"id=(\d+)", resp.body).group(1))

        # Simulate the chain-snapshot pass (chase worker would do this).
        store.update_ref(
            ref_id,
            meta_patch={
                "primary_cite_key": "fischer13",
                "via_cite_keys": ["miller23a"],
            },
        )
        # And flip the status tag.
        from precis.store.types import Tag

        store.add_tag(
            ref_id,
            Tag.closed("STATUS", "established"),
            set_by="chase",
            replace_prefix=True,
        )

        out = h.get(id=ref_id)
        body = out.body
        assert "primary: fischer13" in body
        assert "begat by:" in body
        assert "miller23a" in body
        assert "fischer13  (primary)" in body
        assert "STATUS:established" in body

    def test_get_renders_dead_chain_reason(self, store) -> None:
        """dead_chain is eight causally different terminal states behind one
        tag — the view must surface meta.dead_reason (chase._set_status
        records it on every transition), or "acquisition failed" and
        "well-cited chunk forced an unresolvable hop" read identically
        (gr271239)."""
        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(title="t", body="claim body", cited_in="miller23a")
        ref_id = int(_search(r"id=(\d+)", resp.body).group(1))

        store.update_ref(ref_id, meta_patch={"dead_reason": "no_resolvable_cite"})
        from precis.store.types import Tag

        store.add_tag(
            ref_id,
            Tag.closed("STATUS", "dead_chain"),
            set_by="chase",
            replace_prefix=True,
        )

        body = h.get(id=ref_id).body
        assert "status: STATUS:dead_chain (reason=no_resolvable_cite)" in body

    def test_get_renders_misattribution_links(self, store) -> None:
        """When a user has flagged a chain hop as a misattribution
        (``link(kind='finding', id=N, link='paper:badcite~7',
        rel='misattributes')``), the begat-chain render surfaces it
        under a dedicated ``misattributed via:`` block so the reader
        sees both what the chase traced to and what the user
        explicitly disowned."""
        _seed_paper(store, cite_key="miller23a")
        bad_id = _seed_paper(store, cite_key="badcite99")
        h = _make_handler(store)
        resp = h.put(
            title="t",
            body="claim body",
            scope={},
            cited_in="miller23a",
        )
        ref_id = int(_search(r"id=(\d+)", resp.body).group(1))

        # Attach a misattribution link directly via the store —
        # mirrors what `link(kind='finding', ..., rel='misattributes')`
        # would write at the agent surface.
        store.add_link(
            src_ref_id=ref_id,
            dst_ref_id=bad_id,
            dst_pos=0,
            relation="misattributes",
        )

        out = h.get(id=ref_id)
        body = out.body
        assert "misattributed via:" in body
        assert "badcite99~0" in body

    def test_hub_get_suppresses_redundant_claim_echo(self, store) -> None:
        """A taproot claim hub's body IS its title verbatim (mint_hub
        writes the sentence to both). The get render should show ``title:``
        once and NOT echo the identical sentence back under ``claim:`` —
        that duplication reads as accidental, not DRY."""
        claim = CanonicalClaim(
            sentence="Graphene exhibits ballistic electron transport at 300 K.",
            scope={"material": "graphene"},
        )
        hub_id = mint_hub(store, claim)
        h = _make_handler(store)
        body = h.get(id=hub_id).body
        assert f"title: {claim.sentence}" in body
        assert "\nclaim:\n" not in body  # no redundant echo block

    def test_plain_finding_still_shows_claim_body(self, store) -> None:
        """A non-hub finding's body carries the setup envelope, so it
        differs from the title and the ``claim:`` block still renders."""
        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(
            title="short title",
            body="the full claim plus its setup context, longer than the title",
            scope={},
            cited_in="miller23a",
        )
        ref_id = int(_search(r"id=(\d+)", resp.body).group(1))
        body = h.get(id=ref_id).body
        assert "claim:" in body
        assert "setup context" in body


class TestFisheyeExtentLadder:
    """``get(view=<extent>)`` (docs/backlog/claim-graph-neighborhood-read.md)
    opens the ``kwd|summary|verbatim|fisheye|fisheye+1hop`` eye ladder on a
    finding — including a claim hub's claim-graph neighborhood at
    ``fisheye+1hop``, previously unreachable from the hub side at all
    (the ring only fired when mined out of a citing draft chunk)."""

    def test_fisheye_1hop_surfaces_the_claim_graph(self, store) -> None:
        """Before this change ``SEMANTIC_RELATIONS`` excluded every claim
        relation, so this assertion would have failed outright — the ring
        rendered nothing of the hub's claim graph."""
        from precis.taproot.hub import attach_evidence, link_claims

        claim = CanonicalClaim(
            sentence="Bilayer graphene opens a bandgap under a perpendicular field.",
            scope={"material": "graphene"},
        )
        hub_id = mint_hub(store, claim)
        supporter = _seed_paper(store, cite_key="est23a")
        opponent = _seed_paper(store, cite_key="contra23a")
        sharper = mint_hub(
            store,
            CanonicalClaim(
                sentence="Bilayer graphene opens a tunable bandgap of up to 250 meV.",
                scope={"material": "graphene"},
            ),
        )
        attach_evidence(
            store,
            hub_ref_id=hub_id,
            paper_ref_id=supporter,
            role="establishes",
            meta={"support": "yes", "verified_by": "test"},
            set_by="system",
        )
        attach_evidence(
            store,
            hub_ref_id=hub_id,
            paper_ref_id=opponent,
            role="contradicts",
            meta={"support": "no", "verified_by": "test"},
            set_by="system",
        )
        link_claims(
            store,
            from_hub_ref_id=sharper,
            to_hub_ref_id=hub_id,
            relation="refines",
            set_by="system",
        )

        h = _make_handler(store)
        out = h.get(id=hub_id, view="fisheye+1hop")

        assert "— linked (1 hop) —" in out.body
        assert "Claim graph:" in out.body
        # Every edge here points AT the hub, so each reads from the hub's
        # side: the inverse slug where one exists, ``<-slug`` where not.
        assert f"<-establishes: pa{supporter}" in out.body
        assert f"contradicted-by: pa{opponent}" in out.body
        assert f"<-refines: fi{sharper}" in out.body

    def test_fisheye_1hop_carries_the_posture_header(self, store) -> None:
        from precis.taproot.hub import attach_evidence

        claim = CanonicalClaim(
            sentence="Bilayer graphene opens a bandgap under a perpendicular field.",
            scope={"material": "graphene"},
        )
        hub_id = mint_hub(store, claim)
        paper = _seed_paper(store, cite_key="post23a")
        attach_evidence(
            store,
            hub_ref_id=hub_id,
            paper_ref_id=paper,
            role="corroborates",
            meta={"support": "yes", "verified_by": "test"},
            set_by="system",
        )

        h = _make_handler(store)
        out = h.get(id=hub_id, view="fisheye+1hop")

        assert "◆ claim hub —" in out.body
        assert "state:" in out.body
        assert "support:" in out.body
        # posture line precedes the rendered eye body
        assert out.body.index("◆ claim hub") < out.body.index(claim.sentence)

    def test_bad_view_falls_through_to_base_handler_unchanged(self, store) -> None:
        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(
            title="t",
            body="claim body",
            scope={},
            cited_in="miller23a",
        )
        ref_id = int(_search(r"id=(\d+)", resp.body).group(1))
        with pytest.raises(Unsupported):
            h.get(id=ref_id, view="not-a-real-view")

    def test_non_hub_finding_eye_has_no_claim_hub_header(self, store) -> None:
        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(
            title="t",
            body="claim body",
            scope={},
            cited_in="miller23a",
        )
        ref_id = int(_search(r"id=(\d+)", resp.body).group(1))

        out = h.get(id=ref_id, view="fisheye+1hop")

        assert "◆ claim hub" not in out.body


# ── get(id=<pub_id>) — reverse lookup (gr178763 item 1) ───────────────


class TestGetByPubId:
    """A draft cites a finding/claim-hub by its ``[<pub_id>]`` placeholder
    token; ``get(id=<pub_id>)`` must resolve it to the same render as
    ``get(id=<ref_id>)`` — previously only internal
    ``find_hub_by_pub_id`` / ``precis resolve`` bridged the gap."""

    def test_get_by_pub_id_resolves_hub(self, store) -> None:
        hub_id = mint_hub(
            store,
            CanonicalClaim(
                sentence="Pd/C catalyzes Suzuki coupling at room temperature.",
                scope={"material": "Pd/C"},
            ),
        )
        with store.pool.connection() as conn:
            pub_id = conn.execute(
                "SELECT id_value FROM ref_identifiers "
                "WHERE ref_id = %s AND id_kind = 'pub_id'",
                (hub_id,),
            ).fetchone()[0]
        h = _make_handler(store)

        by_pub_id = h.get(id=pub_id).body
        by_ref_id = h.get(id=hub_id).body
        # denonce: the record frame's per-response nonce differs per read (gr739333)
        assert denonce(by_pub_id) == denonce(by_ref_id)
        assert f"finding {hub_id}" in by_pub_id

    def test_get_by_pub_id_resolves_plain_finding(self, store) -> None:
        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(
            title="t",
            body="claim body",
            scope={"electrode": "Cu"},
            cited_in="miller23a",
        )
        ref_id = int(_search(r"id=(\d+)", resp.body).group(1))
        pub_id = _search(r"pub_id=(\w+)", resp.body).group(1)

        by_pub_id = h.get(id=pub_id).body
        by_ref_id = h.get(id=ref_id).body
        assert denonce(by_pub_id) == denonce(by_ref_id)

    def test_get_by_unknown_pub_id_raises_not_found(self, store) -> None:
        from precis.errors import NotFound

        h = _make_handler(store)
        with pytest.raises(NotFound, match="no finding with pub_id='deadbeef'"):
            h.get(id="deadbeef")

    def test_get_still_rejects_non_numeric_non_pub_id_form(self, store) -> None:
        """Sanity: the pub_id fallback doesn't mask other malformed-id
        shapes — an id that could never be a pub_id (wrong alphabet/length)
        still surfaces the same 'not found' story as an unknown pub_id,
        never a confusing 'must be an integer' regression for this kind."""
        from precis.errors import NotFound

        h = _make_handler(store)
        with pytest.raises(NotFound):
            h.get(id="not-a-real-handle!!")


# ── search override ─────────────────────────────────────────────────


class TestSearch:
    """The search() override on FindingHandler: status-axis default,
    TOON table shape ``id | title | setup | primary``, and the
    'requires q= or status=/tags=' error path."""

    def _seed_finding(
        self,
        store,
        *,
        cite_key: str,
        title: str,
        body: str,
        scope: dict | None = None,
        status: str = "tracing",
        primary: str | None = None,
    ) -> int:
        from precis.store.types import Tag

        _seed_paper(store, cite_key=cite_key)
        h = _make_handler(store)
        resp = h.put(title=title, body=body, scope=scope or {}, cited_in=cite_key)
        ref_id = int(_search(r"id=(\d+)", resp.body).group(1))
        if status != "tracing":
            store.add_tag(
                ref_id,
                Tag.closed("STATUS", status),
                set_by="chase",
                replace_prefix=True,
            )
        if primary is not None:
            store.update_ref(ref_id, meta_patch={"primary_cite_key": primary})
        return ref_id

    def test_default_filters_to_established(self, store) -> None:
        """``search(q='...')`` with no ``status=`` returns only
        established findings; the tracing row is filtered out."""
        established = self._seed_finding(
            store,
            cite_key="paper-est",
            title="established claim about photocatalysis",
            body="photocatalysis claim body",
            status="established",
            primary="primary-src",
        )
        self._seed_finding(
            store,
            cite_key="paper-trc",
            title="in-flight claim about photocatalysis",
            body="photocatalysis claim body 2",
            status="tracing",
        )
        h = _make_handler(store)
        out = h.search(q="photocatalysis")
        assert "id\ttitle\tsetup\tprimary" in out.body or "id" in out.body
        assert str(established) in out.body
        # The tracing row must not surface under the default filter.
        assert "in-flight claim" not in out.body

    def test_status_override_returns_tracing_only(self, store) -> None:
        """``status='tracing'`` filters to in-flight findings."""
        self._seed_finding(
            store,
            cite_key="paper-est2",
            title="established cathode claim",
            body="cathode claim body",
            status="established",
            primary="primary-src",
        )
        tracing_id = self._seed_finding(
            store,
            cite_key="paper-trc2",
            title="in-flight cathode claim",
            body="cathode claim body 2",
            status="tracing",
        )
        h = _make_handler(store)
        out = h.search(q="cathode", status="tracing")
        assert str(tracing_id) in out.body
        assert "established cathode claim" not in out.body

    def test_status_star_returns_all(self, store) -> None:
        """``status='*'`` skips the STATUS filter entirely."""
        a = self._seed_finding(
            store,
            cite_key="paper-est3",
            title="kV claim A",
            body="kV body A",
            status="established",
            primary="primary-src",
        )
        b = self._seed_finding(
            store,
            cite_key="paper-trc3",
            title="kV claim B",
            body="kV body B",
            status="tracing",
        )
        h = _make_handler(store)
        out = h.search(q="kV", status="*")
        assert str(a) in out.body
        assert str(b) in out.body

    def test_toon_shape_id_title_setup_primary(self, store) -> None:
        """Result body carries a tab-separated header
        ``id\\ttitle\\tsetup\\tprimary`` plus one row per hit."""
        self._seed_finding(
            store,
            cite_key="paper-shape",
            title="MOSCAP gate-bias 2.4 kV",
            body="device prep at 2.4 kV body text",
            scope={"electrode": "Cu", "ambient": "N2"},
            status="established",
            primary="fischer13",
        )
        h = _make_handler(store)
        out = h.search(q="MOSCAP")
        lines = out.body.splitlines()
        # TOON header row (D2 agent-table): one column-name per
        # tab-delimited cell.
        header_lines = [ln for ln in lines if "title" in ln and "setup" in ln]
        assert header_lines, f"expected TOON header line, got:\n{out.body}"
        body_row = [ln for ln in lines if "Cu" in ln]
        assert body_row, f"expected scope cell with Cu, got:\n{out.body}"
        # primary cite_key in the same row.
        assert "fischer13" in body_row[0]

    def test_q_required_when_no_status_or_tags(self, store) -> None:
        """No q= and no status= raises BadInput at the boundary."""
        h = _make_handler(store)
        with pytest.raises(BadInput, match="requires q="):
            h.search(status="*")

    def test_default_cohort_excludes_acquiring(self, store) -> None:
        """AC #6: the default search() cohort is an allowlist
        (established + taproot hubs) — an ``acquiring`` finding is
        excluded by construction, no filter edit involved. An explicit
        ``status='acquiring'`` filter does return it."""
        mem_id = _seed_memory(store)
        h = _make_handler(store)
        resp = h.put(
            title="acquiring claim about batteries",
            body="battery claim body awaiting a paper",
            wants=[{"doi": "10.1234/battery-claim"}],
            provenance=f"memory:{mem_id}",
        )
        acquiring_id = int(_search(r"id=(\d+)", resp.body).group(1))

        out_default = h.search(q="batteries")
        assert "acquiring claim about batteries" not in out_default.body

        out_filtered = h.search(q="batteries", status="acquiring")
        assert str(acquiring_id) in out_filtered.body
        assert "acquiring claim about batteries" in out_filtered.body

    def test_default_cohort_excludes_refuted(self, store) -> None:
        """The refuted lifecycle's do-not-repropose ledger
        (docs/backlog/quest-dossier-dialectic.md §"Refuted lifecycle"): a
        ``STATUS:refuted`` finding is excluded from the default (no
        ``status=``) cohort — same allowlist shape as
        ``test_default_cohort_excludes_acquiring`` — but returned by an
        explicit ``status='refuted'`` filter."""
        refuted_id = self._seed_finding(
            store,
            cite_key="paper-ref",
            title="refuted claim about superconductivity",
            body="superconductivity claim body, since refuted",
            status="refuted",
        )
        h = _make_handler(store)

        out_default = h.search(q="superconductivity")
        assert "refuted claim about superconductivity" not in out_default.body

        out_filtered = h.search(q="superconductivity", status="refuted")
        assert str(refuted_id) in out_filtered.body
        assert "refuted claim about superconductivity" in out_filtered.body

    def test_recency_list_when_only_status_supplied(self, store) -> None:
        """``search(status='tracing')`` with no q= returns a recency
        list of tracing findings (mirrors the base handler's
        empty-q fallback shape)."""
        rid = self._seed_finding(
            store,
            cite_key="paper-rec",
            title="recency claim",
            body="recency body",
            status="tracing",
        )
        h = _make_handler(store)
        out = h.search(status="tracing")
        assert str(rid) in out.body
        assert "recency claim" in out.body


class TestSearchSurfacesHubs:
    """Regression: a taproot claim hub (``TAPROOT:claim``, ``STATUS:canonical``
    — minted by ``taproot/hub.py::mint_hub``) must show up in the DEFAULT
    finding search (no explicit ``status=``) alongside established
    findings, without needing the ``status='*'`` workaround — while an
    ordinary (non-hub) ``STATUS:tracing`` finding stays hidden from that
    same default, and an explicit ``status='established'`` still excludes
    the hub."""

    _CLAIM = CanonicalClaim(
        sentence="Perovskite solar cells degrade rapidly under ultraviolet exposure.",
        scope={"material": "perovskite", "stressor": "UV"},
    )

    def test_default_tags_filter_surfaces_hub(self, store) -> None:
        """``search(tags=['TAPROOT:claim'])`` with no status= returns the
        hub — today the defaulted STATUS:established AND filter wrongly
        excludes it."""
        h = _make_handler(store)
        hub_id = mint_hub(store, self._CLAIM)

        out = h.search(tags=["TAPROOT:claim"])
        assert str(hub_id) in out.body

    def test_default_q_search_surfaces_hub(self, store) -> None:
        """``search(q=<hub text>)`` with no status= returns the hub —
        its title/body is the claim sentence, which is searchable."""
        h = _make_handler(store)
        hub_id = mint_hub(store, self._CLAIM)

        out = h.search(q="Perovskite")
        assert str(hub_id) in out.body

    def test_default_search_still_hides_ordinary_tracing_finding(self, store) -> None:
        """A plain STATUS:tracing (non-hub) finding stays hidden from the
        default search — only hubs are surfaced, not all tracing rows."""
        from precis.store.types import ChunkInsert

        h = _make_handler(store)
        hub_id = mint_hub(store, self._CLAIM)

        ref = store.insert_ref(
            kind="paper", slug="perov-src", title="Perovskite source", meta={}
        )
        store.chunks.insert_chunks(
            ref.id,
            [ChunkInsert(ord=0, text="Perovskite body chunk.", meta={})],
        )
        resp = h.put(
            title="in-flight perovskite claim",
            body="perovskite degradation claim body text",
            cited_in="perov-src",
        )
        tracing_id = int(_search(r"id=(\d+)", resp.body).group(1))

        out = h.search(q="Perovskite")
        assert str(hub_id) in out.body
        assert f"\n{tracing_id}\t" not in out.body
        assert "in-flight perovskite claim" not in out.body

    def test_explicit_status_established_still_excludes_hub(self, store) -> None:
        """An explicit ``status='established'`` is unchanged — the
        defaulted-only OR does not leak into the explicit single-status
        filter."""
        h = _make_handler(store)
        hub_id = mint_hub(store, self._CLAIM)

        out = h.search(q="Perovskite", status="established")
        assert str(hub_id) not in out.body

        out_tags = h.search(tags=["TAPROOT:claim"], status="established")
        assert str(hub_id) not in out_tags.body


class TestSearchTrustAxis:
    """``trust=`` — the epistemic axis, orthogonal to the chase ``status=``.

    A hub's publish posture (``precis.nanopub.state``) plus its evidence
    edges decide the tier; the columns make that posture visible in the
    result table, which is the whole point of searching the claim layer
    before the passages under it.
    """

    _CLAIM = CanonicalClaim(
        sentence="Amine loading raises CO2 capacity in mesoporous silica.",
        scope={"sorbent": "silica"},
    )

    @staticmethod
    def _at_state(store, hub_id: int, state: str) -> None:
        row = store.nanopub_create_publish_row(hub_id)
        if state != "candidate":
            with store.pool.connection() as conn:
                conn.execute(
                    "UPDATE nanopub_publish SET state = %s WHERE id = %s",
                    (state, row.id),
                )
                conn.commit()

    @staticmethod
    def _attach(store, hub_id: int, paper_ref_id: int, *, meta: dict) -> None:
        from precis.taproot.hub import attach_evidence

        attach_evidence(
            store,
            hub_ref_id=hub_id,
            paper_ref_id=paper_ref_id,
            role="corroborates",
            meta=meta,
            set_by="system",
        )

    def test_unknown_trust_value_is_a_sharp_bad_input(self, store) -> None:
        h = _make_handler(store)
        with pytest.raises(BadInput) as exc:
            h.search(q="amine", trust="probably")
        assert "signed" in str(exc.value.options)

    def test_trust_signed_keeps_only_attested_claims(self, store) -> None:
        h = _make_handler(store)
        signed = mint_hub(store, self._CLAIM)
        unsigned = mint_hub(
            store,
            CanonicalClaim(
                sentence="Amine loading raises CO2 capacity in zeolites.",
                scope={"sorbent": "zeolite"},
            ),
        )
        self._at_state(store, signed, "signed")
        self._at_state(store, unsigned, "candidate")

        out = h.search(q="Amine loading", trust="signed")

        assert str(signed) in out.body
        assert f"\n{unsigned}\t" not in out.body

    def test_trust_verified_needs_a_verdict_and_no_dispute(self, store) -> None:
        """A verified supporting edge qualifies; a live ``contradicts`` edge
        disqualifies even when the support is there — the ratchet's blind
        spot is exactly a well-supported claim something now opposes."""
        h = _make_handler(store)
        paper = _seed_paper(store, cite_key="verif23a")
        verified = mint_hub(store, self._CLAIM)
        self._attach(
            store,
            verified,
            paper,
            meta={
                "support": "yes",
                "support_reason": "direct measurement",
                "verified_by": "test",
            },
        )

        withheld = mint_hub(
            store,
            CanonicalClaim(
                sentence="Amine loading raises CO2 capacity in zeolites.",
                scope={"sorbent": "zeolite"},
            ),
        )
        self._attach(store, withheld, paper, meta={"source_handle": "pc1"})

        out = h.search(q="Amine loading", trust="verified")

        assert str(verified) in out.body
        assert f"\n{withheld}\t" not in out.body

    def test_a_negative_verdict_never_counts_as_verified(self, store) -> None:
        """A `corroborates` edge can carry `support: "no"` — `authoring.py`
        writes whatever verdict the supporter attests. Such an edge IS
        verified (someone read it) and supports nothing, so counting mere
        verdict-presence would let a hub whose only evidence refutes it
        answer `trust='verified'` — the exact inversion of the question.

        Regression: shipped that way in 08bbc7a3, caught against live hub
        fi176523, whose sole edge is exactly this shape."""
        h = _make_handler(store)
        paper = _seed_paper(store, cite_key="refuted23a")
        refuted = mint_hub(store, self._CLAIM)
        self._attach(
            store,
            refuted,
            paper,
            meta={
                "support": "no",
                "support_reason": "the passage does not carry the claim",
                "verified_by": "test",
            },
        )

        out = h.search(q="Amine loading", trust="verified")
        assert f"\n{refuted}\t" not in out.body

        # …and the row says so out loud rather than hiding it in a ✓.
        shown = h.search(q="Amine loading")
        assert "0✓ 1✗" in shown.body
        # gr263023: a hub whose only evidence refutes it must carry the
        # ``refuted`` flag, live prod example fi176523.
        assert "refuted" in shown.body

    def test_unjudged_hub_is_not_flagged_refuted(self, store) -> None:
        """A hub with only a *withheld* (unjudged) edge is unverified, not
        refuted — ``verified_count == 0`` must never trip the flag even
        though ``supported_count == 0`` also holds. Getting this backwards
        (flagging every merely-unverified hub as refuted) would be worse
        than the bug gr263023 reports."""
        h = _make_handler(store)
        paper = _seed_paper(store, cite_key="withheld23a")
        withheld = mint_hub(store, self._CLAIM)
        self._attach(store, withheld, paper, meta={"source_handle": "pc1"})

        out = h.search(q="Amine loading")

        assert "refuted" not in out.body
        assert "0✓" in out.body and "1?" in out.body

    def test_trust_disputed_reaches_the_contradicted_cohort(self, store) -> None:
        from precis.taproot.hub import attach_evidence

        h = _make_handler(store)
        paper = _seed_paper(store, cite_key="contra23a")
        disputed = mint_hub(store, self._CLAIM)
        attach_evidence(
            store,
            hub_ref_id=disputed,
            paper_ref_id=paper,
            role="contradicts",
            meta={"support": "no"},
            set_by="system",
        )
        quiet = mint_hub(
            store,
            CanonicalClaim(
                sentence="Amine loading raises CO2 capacity in zeolites.",
                scope={"sorbent": "zeolite"},
            ),
        )

        out = h.search(q="Amine loading", trust="disputed")

        assert str(disputed) in out.body
        assert f"\n{quiet}\t" not in out.body

    def test_trust_excludes_findings_that_were_never_on_the_ladder(self, store) -> None:
        """An ordinary chase finding has no publish posture and never will —
        "give me settled claims" must not answer with it."""
        h = _make_handler(store)
        _seed_paper(store, cite_key="chase23a")
        resp = h.put(
            title="Amine loading raises CO2 capacity somewhere",
            body="an in-flight amine loading claim",
            cited_in="chase23a",
        )
        chase_id = int(_search(r"id=(\d+)", resp.body).group(1))

        out = h.search(q="Amine loading", trust="verified", status="*")

        assert f"\n{chase_id}\t" not in out.body

    def test_posture_columns_render_state_support_and_flags(self, store) -> None:
        h = _make_handler(store)
        paper = _seed_paper(store, cite_key="post23a")
        hub_id = mint_hub(store, self._CLAIM)
        self._at_state(store, hub_id, "reviewed")
        self._attach(
            store,
            hub_id,
            paper,
            meta={"support": "yes", "support_reason": "r", "verified_by": "test"},
        )

        out = h.search(q="Amine loading")

        assert "state" in out.body and "support" in out.body and "flags" in out.body
        assert "reviewed" in out.body
        assert "1✓" in out.body

    def test_tagline_never_reaches_the_agent_facing_payload(self, store) -> None:
        """A hub tagline aids *human recall only* (``precis.workers.
        hub_tagline`` §"Never a source"): it is web-render-only and must
        never appear in the agent-facing search table or evidence view —
        an agent handed the gloss will eventually quote the gloss. Pins
        that ``_posture_cells`` / the evidence renderer keep picking
        explicit fields even though ``HubOverviewRow`` now carries
        ``tagline``. (``view='raw'`` is exempt by contract: it dumps the
        whole row, meta included, for inspection.)"""
        h = _make_handler(store)
        hub_id = mint_hub(store, self._CLAIM)
        store.update_ref(
            hub_id, meta_patch={"tagline": "Amines boost capture", "tagline_by": "llm"}
        )

        out = h.search(q="Amine loading")
        assert str(hub_id) in out.body
        assert "Amines boost capture" not in out.body

        evidence = h.get(id=hub_id, view="evidence")
        assert "Amines boost capture" not in evidence.body

    def test_posture_read_failure_never_fakes_an_unsettled_answer(
        self, store, monkeypatch
    ) -> None:
        """A failed posture read must not be indistinguishable from "nothing
        is settled".

        The columns are signage and degrade to blanks, but the *filter* acts
        on the same read — and a swallowed error there would empty the page
        and render as "no finding matches … at trust='signed'", which is the
        one answer someone deciding what to cite must never be handed on a
        transient DB blip. So the filter path raises and the render path
        does not."""
        h = _make_handler(store)
        hub_id = mint_hub(store, self._CLAIM)

        def _boom(*_a, **_kw):
            raise RuntimeError("posture read exploded")

        monkeypatch.setattr("precis.nanopub.overview.hub_rows", _boom)

        # Filtering: the error surfaces rather than becoming an empty page.
        with pytest.raises(RuntimeError):
            h.search(q="Amine loading", trust="signed")

        # Signage: an unfiltered search still answers, columns degraded.
        out = h.search(q="Amine loading")
        assert str(hub_id) in out.body

    def test_established_only_result_keeps_the_narrow_table(self, store) -> None:
        """No hub in the hit set → no posture columns. A chase finding can
        never carry a publish row, so the extra width would be all blanks."""
        h = _make_handler(store)
        _seed_paper(store, cite_key="narrow23a")
        resp = h.put(
            title="a narrow-table probe claim",
            body="narrow table probe body",
            cited_in="narrow23a",
        )
        finding_id = int(_search(r"id=(\d+)", resp.body).group(1))
        from precis.store.types import Tag

        store.add_tag(finding_id, Tag.closed("STATUS", "established"), set_by="system")

        out = h.search(q="narrow-table probe")

        assert str(finding_id) in out.body
        assert "flags" not in out.body


# ── search_hits() — cross-kind merge stream: live hubs only ──────────


class TestSearchHits:
    """``FindingHandler.search_hits`` — the override
    the claim-layer-in-cross-kind-search design (shipped 2026-09-19) option 1
    installs: the flag flip alone (``supports_search_hits=True``) would
    have handed the cross-kind merge the inherited
    ``NumericRefHandler.search_hits`` — every finding, posture-stripped.
    """

    def test_supports_search_hits_is_flipped_on(self) -> None:
        assert FindingHandler.spec.supports_search_hits is True

    def test_empty_q_returns_no_hits(self, store) -> None:
        h = _make_handler(store)
        assert h.search_hits(q="") == []

    def test_only_live_hubs_surface_not_chase_findings(self, store) -> None:
        h = _make_handler(store)
        hub_id = mint_hub(
            store,
            CanonicalClaim(
                sentence="Palladium accelerates nitrate reduction shx", scope={}
            ),
        )
        _seed_paper(store, cite_key="shx-src")
        resp = h.put(
            title="in-flight claim about nitrate reduction shx",
            body="palladium claim body text shx",
            cited_in="shx-src",
        )
        chase_id = int(_search(r"id=(\d+)", resp.body).group(1))

        hits = h.search_hits(q="Palladium accelerates nitrate reduction shx")
        ref_ids = {hit.ref_id for hit in hits}
        assert hub_id in ref_ids
        assert chase_id not in ref_ids

    def test_refuted_hub_carries_the_refuted_posture(self, store) -> None:
        from precis.taproot.hub import attach_evidence

        h = _make_handler(store)
        hub_id = mint_hub(
            store,
            CanonicalClaim(sentence="Copper catalyzes ammonia synthesis shy", scope={}),
        )
        opponent = _seed_paper(store, cite_key="shy-opp")
        attach_evidence(
            store,
            hub_ref_id=hub_id,
            paper_ref_id=opponent,
            role="establishes",
            meta={"support": "no", "verified_by": "test"},
            set_by="system",
        )

        [hit] = h.search_hits(q="Copper catalyzes ammonia synthesis shy")
        assert hit.ref_id == hub_id
        assert hit.posture == "◆ refuted"

    def test_disputed_hub_carries_the_disputed_posture(self, store) -> None:
        from precis.taproot.hub import attach_evidence

        h = _make_handler(store)
        hub_id = mint_hub(
            store,
            CanonicalClaim(sentence="Iridium boosts oxygen evolution shz", scope={}),
        )
        opponent = _seed_paper(store, cite_key="shz-opp")
        attach_evidence(
            store,
            hub_ref_id=hub_id,
            paper_ref_id=opponent,
            role="contradicts",
            meta={"support": "no"},
            set_by="system",
        )

        [hit] = h.search_hits(q="Iridium boosts oxygen evolution shz")
        assert hit.ref_id == hub_id
        assert hit.posture == "◆ disputed"

    def test_verified_unopposed_hub_carries_the_check_posture(self, store) -> None:
        from precis.taproot.hub import attach_evidence

        h = _make_handler(store)
        hub_id = mint_hub(
            store,
            CanonicalClaim(
                sentence="Ruthenium speeds hydrogen evolution shw", scope={}
            ),
        )
        supporter = _seed_paper(store, cite_key="shw-sup")
        attach_evidence(
            store,
            hub_ref_id=hub_id,
            paper_ref_id=supporter,
            role="establishes",
            meta={"support": "yes", "verified_by": "test"},
            set_by="system",
        )

        [hit] = h.search_hits(q="Ruthenium speeds hydrogen evolution shw")
        assert hit.ref_id == hub_id
        assert hit.posture == "◆ 1✓ unopposed"

    def test_unminted_hub_with_no_evidence_carries_unverified_posture(
        self, store
    ) -> None:
        h = _make_handler(store)
        hub_id = mint_hub(
            store,
            CanonicalClaim(sentence="Nickel foam enables urea oxidation shv", scope={}),
        )

        [hit] = h.search_hits(q="Nickel foam enables urea oxidation shv")
        assert hit.ref_id == hub_id
        assert hit.posture == "◆ unverified"

    def test_exclude_ref_ids_forwarded_to_the_finding_body_leg(self, store) -> None:
        h = _make_handler(store)
        hub_id = mint_hub(
            store,
            CanonicalClaim(sentence="Cobalt oxide splits water shu", scope={}),
        )

        excluded = h.search_hits(
            q="Cobalt oxide splits water shu", exclude_ref_ids=[hub_id]
        )
        assert hub_id not in {hit.ref_id for hit in excluded}

        unfiltered = h.search_hits(q="Cobalt oxide splits water shu")
        assert hub_id in {hit.ref_id for hit in unfiltered}

    def test_include_ref_ids_restricts_to_the_given_set(self, store) -> None:
        h = _make_handler(store)
        hub_a = mint_hub(
            store,
            CanonicalClaim(sentence="Xylonite promotes catalysis alpha sht", scope={}),
        )
        hub_b = mint_hub(
            store,
            CanonicalClaim(sentence="Xylonite promotes catalysis beta sht", scope={}),
        )

        hits = h.search_hits(
            q="Xylonite promotes catalysis sht", include_ref_ids=[hub_a]
        )
        ref_ids = {hit.ref_id for hit in hits}
        assert hub_a in ref_ids
        assert hub_b not in ref_ids


# ── put(supporters=...) — Taproot claim-hub authoring ────────


class TestPutSupportersHubMint:
    """``put(kind='finding', title=, supporters=[...])`` with no
    ``cited_in`` mints/converges a Taproot claim hub via
    ``authoring.seed_claim_hub`` — the single write door
    (``taproot/hub.py``) — instead of a chase finding."""

    def test_supporters_mints_claim_hub_with_evidence(self, store) -> None:
        from precis.taproot.seniority import is_claim_hub

        paper = _seed_paper(store, cite_key="miller23a")
        h = _make_handler(store)
        resp = h.put(
            title="amine loading raises CO2 capacity",
            supporters=[{"paper": "miller23a"}],
            dedup=False,
        )
        m = _search(r"claim hub fi(\d+)", resp.body)
        hub_id = int(m.group(1))
        assert "pub_id=" not in resp.body
        assert "dedup skipped" in resp.body
        assert is_claim_hub(store, hub_id)
        # evidence edge landed paper --role--> hub (not the reverse).
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT relation FROM links WHERE src_ref_id = %s AND dst_ref_id = %s",
                (paper, hub_id),
            ).fetchone()
        assert row is not None
        assert row[0] in ("establishes", "corroborates", "contradicts")

    def test_supporters_converges_onto_existing_hub(self, store) -> None:
        """A second put for the same claim sentence attaches a new
        supporter to the SAME hub rather than minting a duplicate."""
        paper_a = _seed_paper(store, cite_key="paper-a")
        paper_b = _seed_paper(store, cite_key="paper-b")
        h = _make_handler(store)
        sentence = "amine loading raises CO2 capacity"
        r1 = h.put(title=sentence, supporters=[{"paper": "paper-a"}], dedup=False)
        r2 = h.put(title=sentence, supporters=[{"paper": "paper-b"}], dedup=False)
        hub1 = int(_search(r"claim hub fi(\d+)", r1.body).group(1))
        hub2 = int(_search(r"claim hub fi(\d+)", r2.body).group(1))
        assert hub1 == hub2
        for paper in (paper_a, paper_b):
            with store.pool.connection() as conn:
                row = conn.execute(
                    "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s",
                    (paper, hub1),
                ).fetchone()
            assert row is not None

    def test_supporters_and_cited_in_together_rejected(self, store) -> None:
        _seed_paper(store, cite_key="miller23a")
        h = _make_handler(store)
        with pytest.raises(BadInput, match="different modes"):
            h.put(
                title="t",
                supporters=[{"paper": "miller23a"}],
                cited_in="miller23a",
            )

    def test_supporters_with_empty_claim_rejected(self, store) -> None:
        _seed_paper(store, cite_key="miller23a")
        h = _make_handler(store)
        with pytest.raises(BadInput):
            h.put(supporters=[{"paper": "miller23a"}])  # no title, no body

    def test_supporters_lint_block_present_when_scope_prose(self, store) -> None:
        """A scope value ``lint_scope`` flags as prose surfaces a ``lint
        (advisory, hub already minted):`` block in the response body -- and
        the hub is still minted (advisory, not blocking)."""
        from precis.taproot.seniority import is_claim_hub

        _seed_paper(store, cite_key="miller23a")
        h = _make_handler(store)
        resp = h.put(
            title="amine loading raises CO2 capacity",
            scope={"method": "engineered into printed touch sensors"},
            supporters=[{"paper": "miller23a"}],
            dedup=False,
        )
        assert "lint (advisory, hub already minted):" in resp.body
        assert "scope-free-text" in resp.body

        m = _search(r"claim hub fi(\d+)", resp.body)
        hub_id = int(m.group(1))
        assert is_claim_hub(store, hub_id)

    def test_supporters_prefers_title_over_body_for_sentence(self, store) -> None:
        """When both ``title=`` and ``body=`` are given, the claim sentence
        comes from ``title=`` -- mirroring the retitle path (gr263195): a
        long ``body=`` (e.g. a full paragraph) must never become the claim
        sentence and later fail over-long lint at approve."""
        from precis.taproot.seniority import is_claim_hub

        _seed_paper(store, cite_key="miller23a")
        h = _make_handler(store)
        title = "Amine loading raises CO2 capacity."
        resp = h.put(
            title=title,
            body="A much longer body paragraph describing the same finding "
            "in far more detail than the short title above.",
            supporters=[{"paper": "miller23a"}],
            dedup=False,
        )
        assert f"claim: {title}" in resp.body

        m = _search(r"claim hub fi(\d+)", resp.body)
        hub_id = int(m.group(1))
        assert is_claim_hub(store, hub_id)
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT title FROM refs WHERE ref_id = %s", (hub_id,)
            ).fetchone()
        assert row is not None
        assert row[0] == title

    def test_supporters_no_lint_block_when_clean(self, store) -> None:
        """A clean scope/sentence -- no ``notation``/``scope_lint``
        warnings -- omits the lint block entirely."""
        _seed_paper(store, cite_key="miller23a")
        h = _make_handler(store)
        resp = h.put(
            title="amine loading raises CO2 capacity",
            scope={"material": "amine"},
            supporters=[{"paper": "miller23a"}],
            dedup=False,
        )
        assert "lint (advisory, hub already minted):" not in resp.body

    def test_normal_chase_finding_path_unaffected(self, store) -> None:
        """cited_in-only (no supporters=) still walks the ordinary
        chase-finding creation path unchanged."""
        _seed_paper(store, cite_key="miller23a")
        h = _make_handler(store)
        resp = h.put(title="t", body="b", cited_in="miller23a")
        assert "created finding id=" in resp.body
        assert "STATUS:tracing" in resp.body


class TestPutAcquisitionMode:
    """``put(kind='finding', wants=[...], provenance=...)`` — the third
    mint mode (acquisition-mode findings): a claim whose supporting
    paper isn't in the corpus yet. AC #1 / #2 / #8 (regression)."""

    def test_retired_want_is_refused_or_skipped(self, store: Store) -> None:
        doi = "10.1234/retired-evidence"
        retired_id, _ = store.upsert_stub_paper(identifiers=[("doi", doi)])
        store.retire_ref(retired_id)
        provenance = f"memory:{_seed_memory(store)}"
        h = _make_handler(store)
        hint = render_verb("edit", "paper", id=f"pa{retired_id}").removesuffix("}")

        with pytest.raises(Gone, match=f"retired paper pa{retired_id}") as refusal:
            h.put(
                title="claim", body="body", wants=[{"doi": doi}], provenance=provenance
            )
        assert hint in str(refusal.value)

        response = h.put(
            title="claim",
            body="body",
            wants=[{"doi": doi}, {"doi": "10.1234/live-evidence"}],
            provenance=provenance,
        )
        assert "awaiting evidence from 1 paper(s)" in response.body
        assert "skipped:" in response.body and hint in response.body
        fid = int(_search(r"id=(\d+)", response.body).group(1))
        (link,) = store.links_for(fid, direction="out", relation="awaits-evidence")
        assert link.dst_ref_id != retired_id

    def test_wants_mints_acquiring_finding_with_linked_stub(self, store) -> None:
        """AC #1: mints STATUS:acquiring, a DREAM:acquire stub linked
        awaits-evidence, and the stub is claimable by fetch_oa (carries
        the doi)."""
        from precis.workers.fetch_oa import claim_stubs_to_fetch

        mem_id = _seed_memory(store)
        h = _make_handler(store)
        resp = h.put(
            title="claim awaiting a paper",
            body="claim body text that needs grounding",
            wants=[{"doi": "10.1234/acquire-test"}],
            provenance=f"memory:{mem_id}",
        )
        assert "STATUS:acquiring" in resp.body
        fid = int(_search(r"id=(\d+)", resp.body).group(1))

        tag_strs = {str(t) for t in store.tags_for(fid)}
        assert "STATUS:acquiring" in tag_strs

        awaits = store.links_for(fid, direction="out", relation="awaits-evidence")
        assert len(awaits) == 1
        stub_id = awaits[0].dst_ref_id
        stub_ref = store.get_ref(kind="paper", id=stub_id)
        assert stub_ref is not None
        assert stub_ref.pdf_sha256 is None  # a bare stub, nothing ingested yet
        stub_tags = {str(t) for t in store.tags_for(stub_id)}
        assert "DREAM:acquire" in stub_tags

        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT id_value FROM ref_identifiers "
                "WHERE ref_id = %s AND id_kind = 'doi'",
                (stub_id,),
            ).fetchone()
        assert row is not None and row[0] == "10.1234/acquire-test"

        # The provenance link (derived-from, the weakened no-thin-air
        # anchor) landed too.
        provenance_links = store.links_for(
            fid, direction="out", relation="derived-from"
        )
        assert any(link.dst_ref_id == mem_id for link in provenance_links)

        # fetch_oa's own claim query picks up the stub (doi-fetchable).
        with store.pool.connection() as conn:
            claimed = claim_stubs_to_fetch(conn, limit=10)
        assert any(c.ref_id == stub_id for c in claimed)

    def test_title_url_want_mints_stub_without_fetchable_id(self, store) -> None:
        """A ``{'title':…,'url':…}`` descriptor is valid (AC #1's other
        shape) but mints a stub fetch_oa can't auto-claim (no doi/arxiv/
        s2) — it waits on the hand-download queue instead."""
        from precis.workers.fetch_oa import claim_stubs_to_fetch

        mem_id = _seed_memory(store)
        h = _make_handler(store)
        resp = h.put(
            title="claim awaiting an unindexed paper",
            body="claim body text",
            wants=[{"title": "Some Preprint", "url": "https://example.org/paper.pdf"}],
            provenance=f"memory:{mem_id}",
        )
        assert "STATUS:acquiring" in resp.body
        fid = int(_search(r"id=(\d+)", resp.body).group(1))
        awaits = store.links_for(fid, direction="out", relation="awaits-evidence")
        assert len(awaits) == 1
        stub_id = awaits[0].dst_ref_id
        with store.pool.connection() as conn:
            claimed = claim_stubs_to_fetch(conn, limit=10)
        assert not any(c.ref_id == stub_id for c in claimed)

    def test_missing_provenance_rejected(self, store) -> None:
        """AC #2: no provenance= is BadInput naming the missing piece."""
        h = _make_handler(store)
        with pytest.raises(BadInput, match="provenance"):
            h.put(
                title="t",
                body="b",
                wants=[{"doi": "10.1234/acquire-test"}],
            )

    def test_link_rel_provenance_folds_into_provenance(self, store) -> None:
        """gr661901: the ``link=<handle>, rel='provenance'`` near-miss
        fills ``provenance=`` — the same derived-from edge mints, once,
        with no leftover edge on the unregistered 'provenance' rel."""
        mem_id = _seed_memory(store)
        h = _make_handler(store)
        resp = h.put(
            title="claim awaiting a paper",
            body="claim body text that needs grounding",
            wants=[{"doi": "10.1234/acq-linkfold"}],
            link=f"memory:{mem_id}",
            rel="provenance",
        )
        assert "STATUS:acquiring" in resp.body
        fid = int(_search(r"id=(\d+)", resp.body).group(1))
        out_links = store.links_for(fid, direction="out")
        derived = [ln for ln in out_links if ln.relation == "derived-from"]
        assert len(derived) == 1
        assert derived[0].dst_ref_id == mem_id
        assert all(ln.relation != "provenance" for ln in out_links)

    def test_link_rel_derived_from_folds_into_provenance(self, store) -> None:
        """gr661901: ``rel='derived-from'`` spells the same provenance
        edge — it folds too when ``provenance=`` is absent."""
        mem_id = _seed_memory(store)
        h = _make_handler(store)
        resp = h.put(
            title="claim awaiting a paper",
            body="claim body text that needs grounding",
            wants=[{"doi": "10.1234/acq-linkfold2"}],
            link=f"memory:{mem_id}",
            rel="derived-from",
        )
        assert "STATUS:acquiring" in resp.body
        fid = int(_search(r"id=(\d+)", resp.body).group(1))
        derived = store.links_for(fid, direction="out", relation="derived-from")
        assert len(derived) == 1
        assert derived[0].dst_ref_id == mem_id

    def test_link_rel_provenance_with_provenance_becomes_derived_from(
        self, store
    ) -> None:
        """gr661901: ``provenance=`` given AND ``link=`` carrying the
        unregistered ``rel='provenance'`` — the extra link lands as the
        derived-from edge the caller meant instead of dying on the links
        FK."""
        mem_id = _seed_memory(store)
        other_id = _seed_memory(store, text="a second research note")
        h = _make_handler(store)
        resp = h.put(
            title="claim awaiting a paper",
            body="claim body text that needs grounding",
            wants=[{"doi": "10.1234/acq-linkfold3"}],
            provenance=f"memory:{mem_id}",
            link=f"memory:{other_id}",
            rel="provenance",
        )
        assert "STATUS:acquiring" in resp.body
        fid = int(_search(r"id=(\d+)", resp.body).group(1))
        derived = store.links_for(fid, direction="out", relation="derived-from")
        assert {ln.dst_ref_id for ln in derived} == {mem_id, other_id}

    def test_link_with_other_rel_still_requires_provenance(self, store) -> None:
        """gr661901: a ``link=`` carrying another rel stays the extra
        link — it does not fill ``provenance=``, and the refusal names
        provenance as a top-level arg."""
        mem_id = _seed_memory(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="provenance") as exc:
            h.put(
                title="t",
                body="b",
                wants=[{"doi": "10.1234/acquire-test"}],
                link=f"memory:{mem_id}",
                rel="related-to",
            )
        assert "top-level arg" in str(exc.value)

    def test_empty_wants_rejected(self, store) -> None:
        """AC #2: empty wants= is BadInput naming the missing piece."""
        mem_id = _seed_memory(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="wants"):
            h.put(title="t", body="b", wants=[], provenance=f"memory:{mem_id}")

    def test_want_descriptor_missing_identifier_rejected(self, store) -> None:
        """A wants= entry that carries neither doi/arxiv nor title+url
        is rejected."""
        mem_id = _seed_memory(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="doi=, arxiv=, or both title="):
            h.put(
                title="t",
                body="b",
                wants=[{"title": "no url here"}],
                provenance=f"memory:{mem_id}",
            )

    def test_wants_and_cited_in_together_rejected(self, store) -> None:
        _seed_paper(store, cite_key="miller23a")
        mem_id = _seed_memory(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="separate mode"):
            h.put(
                title="t",
                body="b",
                wants=[{"doi": "10.1234/acquire-test"}],
                cited_in="miller23a",
                provenance=f"memory:{mem_id}",
            )

    def test_wants_and_supporters_together_rejected(self, store) -> None:
        _seed_paper(store, cite_key="miller23a")
        mem_id = _seed_memory(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="different modes"):
            h.put(
                title="t",
                wants=[{"doi": "10.1234/acquire-test"}],
                supporters=[{"paper": "miller23a"}],
                provenance=f"memory:{mem_id}",
            )

    def test_ordinary_and_hub_modes_unaffected(self, store) -> None:
        """AC #8 (regression): the ordinary cited_in= mint and the
        taproot supporters= hub mint are unchanged by the new mode."""
        _seed_paper(store, cite_key="miller23a")
        h = _make_handler(store)
        ordinary = h.put(title="t1", body="b1", cited_in="miller23a")
        assert "created finding id=" in ordinary.body
        assert "STATUS:tracing" in ordinary.body

        hub = h.put(
            title="amine loading raises CO2 capacity",
            supporters=[{"paper": "miller23a"}],
            dedup=False,
        )
        assert "claim hub fi" in hub.body


# ── link(rel=...) — Taproot evidence/refine routing ──────────


class TestLinkTaprootRouting:
    """``link(kind='finding', id='fi<hub>', rel=..., target=...)`` — a
    claim-hub source + a Taproot relation routes through the single write
    door (``taproot/hub.py``) rather than a raw ``add_link``; everything
    else (a non-hub source, a non-Taproot relation) falls through to the
    generic :class:`~precis.handlers._numeric_ref.NumericRefHandler.link`.
    """

    def _mint_hub(self, store, *, sentence: str, scope=None) -> int:
        from precis.taproot.canon import CanonicalClaim
        from precis.taproot.hub import mint_hub

        return mint_hub(store, CanonicalClaim(sentence=sentence, scope=scope or {}))

    def test_establishes_on_hub_routes_to_attach_evidence(self, store) -> None:
        hub_id = self._mint_hub(store, sentence="Pd/C catalyzes Suzuki coupling.")
        paper = _seed_paper(store, cite_key="miller23a")
        with store.pool.connection() as conn:
            chunk_id = conn.execute(
                "SELECT chunk_id FROM chunks WHERE ref_id = %s ORDER BY ord LIMIT 1",
                (paper,),
            ).fetchone()[0]
        h = _make_handler(store)
        out = h.link(id=f"fi{hub_id}", target=f"pc{chunk_id}", rel="establishes")
        assert f"fi{hub_id}" in out.body

        # The evidence edge carries the hub-write shape: paper --role--> hub
        # (attach_evidence's direction), not a raw finding->target add_link.
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT relation, src_chunk_id FROM links "
                "WHERE src_ref_id = %s AND dst_ref_id = %s",
                (paper, hub_id),
            ).fetchone()
        assert row is not None
        assert row[0] == "establishes"
        assert row[1] == chunk_id  # grounded at the pc<id> passage
        # No edge the OTHER way (a raw add_link from the handler's generic
        # door would have gone hub -> target instead).
        with store.pool.connection() as conn:
            reverse = conn.execute(
                "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s",
                (hub_id, paper),
            ).fetchone()
        assert reverse is None

    def test_multi_article_target_adds_advisory(self, store) -> None:
        hub_id = self._mint_hub(store, sentence="Pd/C catalyzes Suzuki coupling.")
        plain = _seed_paper(store, cite_key="plainpaper")
        multi = _seed_paper(store, cite_key="multipaper")
        from precis.store.types import Tag

        store.add_tag(multi, Tag.open("multi-article"))
        h = _make_handler(store)
        out = h.link(id=f"fi{hub_id}", target=f"pa{plain}", rel="corroborates")
        assert "multi-article" not in out.body
        out = h.link(id=f"fi{hub_id}", target=f"pa{multi}", rel="corroborates")
        assert "evidence attached" in out.body
        assert "advisory" in out.body and "multi-article" in out.body

    def test_corroborates_ref_level_target_grounds_whole_paper(self, store) -> None:
        hub_id = self._mint_hub(store, sentence="Pd/C catalyzes Suzuki coupling.")
        paper = _seed_paper(store, cite_key="wholepaper")
        h = _make_handler(store)
        h.link(id=f"fi{hub_id}", target=f"pa{paper}", rel="corroborates")
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT relation, src_chunk_id FROM links "
                "WHERE src_ref_id = %s AND dst_ref_id = %s",
                (paper, hub_id),
            ).fetchone()
        assert row is not None
        assert row[0] == "corroborates"
        assert row[1] is None  # ref-level: no grounding chunk

    def test_establishes_unresolvable_target_raises(self, store) -> None:
        hub_id = self._mint_hub(store, sentence="Pd/C catalyzes Suzuki coupling.")
        h = _make_handler(store)
        with pytest.raises(BadInput):
            h.link(id=f"fi{hub_id}", target="pc999999999", rel="establishes")

    def test_contradicts_on_hub_evidence_target_is_refused(self, store) -> None:
        """The ``HUB_ROLES`` branch refuses ``rel='contradicts'`` even
        though it's still a valid role in ``HUB_ROLES``/``attach_evidence``
        (Part 2's future programmatic use) — this agent-facing door can't
        file it manually (docs/backlog/disputes-edge-nonblocking-
        disagreement.md D1-D4). ``establishes``/``corroborates`` keep
        working, exercised by the sibling tests above."""
        hub_id = self._mint_hub(store, sentence="Pd/C catalyzes Suzuki coupling.")
        paper = _seed_paper(store, cite_key="contrarefused")
        with store.pool.connection() as conn:
            chunk_id = conn.execute(
                "SELECT chunk_id FROM chunks WHERE ref_id = %s ORDER BY ord LIMIT 1",
                (paper,),
            ).fetchone()[0]
        h = _make_handler(store)
        with pytest.raises(BadInput, match="adjudication-derived"):
            h.link(id=f"fi{hub_id}", target=f"pc{chunk_id}", rel="contradicts")
        # Nothing written either direction.
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s",
                (paper, hub_id),
            ).fetchone()
        assert row is None

    def test_refines_routes_to_link_claims(self, store) -> None:
        original = self._mint_hub(store, sentence="Original claim.")
        sharper = self._mint_hub(store, sentence="Sharper, reworded claim.")
        h = _make_handler(store)
        out = h.link(id=f"fi{sharper}", target=f"fi{original}", rel="refines")
        assert "refines" in out.body
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT relation FROM links WHERE src_ref_id = %s AND dst_ref_id = %s",
                (sharper, original),
            ).fetchone()
        assert row is not None and row[0] == "refines"

    def test_explains_routes_to_link_claims_mechanism_to_effect(self, store) -> None:
        effect = self._mint_hub(store, sentence="Nanoporous gold oxidizes CO.")
        mechanism = self._mint_hub(
            store, sentence="Undercoordinated gold atoms of nanoporous gold bind O2."
        )
        h = _make_handler(store)
        out = h.link(id=f"fi{mechanism}", target=f"fi{effect}", rel="explains")
        assert f"fi{mechanism} --explains--> fi{effect}" in out.body
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT src_ref_id, dst_ref_id FROM links WHERE relation = 'explains'"
            ).fetchall()
        assert rows == [(mechanism, effect)]
        # the closing direction is refused (cycle), through the same door
        with pytest.raises(BadInput, match="cycle"):
            h.link(id=f"fi{effect}", target=f"fi{mechanism}", rel="explains")

    def test_corroborates_remove_deletes_the_grounded_paper_to_hub_edge(
        self, store
    ) -> None:
        """``mode='remove'`` must mirror ``attach_evidence``'s direction
        (paper --role--> hub): attach a chunk-grounded ``corroborates`` edge,
        remove it the same way, and confirm it's actually gone (not a
        silent no-op from probing hub->paper)."""
        from precis.taproot.seniority import derive_evidence

        hub_id = self._mint_hub(store, sentence="Pd/C catalyzes Suzuki coupling.")
        paper = _seed_paper(store, cite_key="removeme")
        with store.pool.connection() as conn:
            chunk_id = conn.execute(
                "SELECT chunk_id FROM chunks WHERE ref_id = %s ORDER BY ord LIMIT 1",
                (paper,),
            ).fetchone()[0]
        h = _make_handler(store)
        h.link(id=f"fi{hub_id}", target=f"pc{chunk_id}", rel="corroborates")
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT relation, src_chunk_id FROM links "
                "WHERE src_ref_id = %s AND dst_ref_id = %s",
                (paper, hub_id),
            ).fetchone()
        assert row is not None and row[1] == chunk_id  # attached + grounded

        out = h.link(
            id=f"fi{hub_id}", target=f"pc{chunk_id}", rel="corroborates", mode="remove"
        )
        assert "removed 1" in out.body

        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
                "AND relation = 'corroborates'",
                (paper, hub_id),
            ).fetchone()
        assert row is None  # the grounded edge is actually gone

        evidence = derive_evidence(store, hub_id)
        all_edges = (
            evidence.originators + evidence.corroborators + evidence.contradictors
        )
        assert all(e.paper_ref_id != paper for e in all_edges)

    def test_establishes_remove_ref_level_deletes_the_whole_paper_edge(
        self, store
    ) -> None:
        """The ref-level (``pa<id>``) shape removes cleanly too — no
        grounding chunk to match, ``src_pos`` resolves to ``None`` on both
        attach and remove."""
        hub_id = self._mint_hub(store, sentence="Pd/C catalyzes Suzuki coupling.")
        paper = _seed_paper(store, cite_key="removemewhole")
        h = _make_handler(store)
        h.link(id=f"fi{hub_id}", target=f"pa{paper}", rel="establishes")
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
                "AND relation = 'establishes'",
                (paper, hub_id),
            ).fetchone()
        assert row is not None

        out = h.link(
            id=f"fi{hub_id}", target=f"pa{paper}", rel="establishes", mode="remove"
        )
        assert "removed 1" in out.body

        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
                "AND relation = 'establishes'",
                (paper, hub_id),
            ).fetchone()
        assert row is None

    def test_refines_remove_falls_through_to_generic_link(self, store) -> None:
        """``rel='refines'`` removal is id->target (the SAME direction the
        generic door handles) — it must fall through to ``super().link``,
        not the HUB_ROLES interception, and still remove the edge."""
        original = self._mint_hub(store, sentence="Original claim.")
        sharper = self._mint_hub(store, sentence="Sharper, reworded claim.")
        h = _make_handler(store)
        h.link(id=f"fi{sharper}", target=f"fi{original}", rel="refines")
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
                "AND relation = 'refines'",
                (sharper, original),
            ).fetchone()
        assert row is not None

        # mode='remove' falls through to the generic (numeric-only) door —
        # unlike the 'add' path above it does not resolve a 'fi<id>' handle.
        h.link(id=sharper, target=f"fi{original}", rel="refines", mode="remove")
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
                "AND relation = 'refines'",
                (sharper, original),
            ).fetchone()
        assert row is None

    def test_contradicts_remove_on_non_hub_finding_falls_through_to_generic_link(
        self, store
    ) -> None:
        """A plain (non-hub) finding's ``contradicts`` removal is NOT a
        HUB_ROLES interception target (the source never resolves to a claim
        hub) — falls through to the generic door, removing the ordinary
        finding->target edge. Seeded directly (``store.add_link``), not via
        ``h.link(rel='contradicts')``: the ADD path itself now refuses a
        manual ``contradicts`` link outside memory<->memory
        (docs/backlog/disputes-edge-nonblocking-disagreement.md D1-D4) —
        this test is about REMOVE routing, not the add-side guard (see
        ``test_contradicts_on_non_hub_finding_falls_through_to_generic_link``
        below for that)."""
        _seed_paper(store, cite_key="source2")
        target_paper = _seed_paper(store, cite_key="rival2")
        h = _make_handler(store)
        resp = h.put(title="t", body="b", cited_in="source2")
        finding_id = int(_search(r"id=(\d+)", resp.body).group(1))
        store.add_link(
            src_ref_id=finding_id, dst_ref_id=target_paper, relation="contradicts"
        )
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s",
                (finding_id, target_paper),
            ).fetchone()
        assert row is not None

        h.link(
            id=finding_id, target=f"pa{target_paper}", rel="contradicts", mode="remove"
        )
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s",
                (finding_id, target_paper),
            ).fetchone()
        assert row is None

    def test_contradicts_on_non_hub_finding_falls_through_to_generic_link(
        self, store
    ) -> None:
        """A plain chase finding (not a claim hub) using rel='contradicts'
        must NOT try attach_evidence — it falls through to the ordinary
        ``NumericRefHandler.link`` door, which now refuses to file a
        manual ``contradicts`` edge outside memory<->memory
        (docs/backlog/disputes-edge-nonblocking-disagreement.md D1-D4) —
        the same guard ``apply_link_ops`` enforces, shared via
        ``guard_and_route_contradicts_disputes``. ``disputes`` is the free,
        non-blocking door for the same shape."""
        _seed_paper(store, cite_key="source")
        target_paper = _seed_paper(store, cite_key="rival")
        h = _make_handler(store)
        resp = h.put(title="t", body="b", cited_in="source")
        finding_id = int(_search(r"id=(\d+)", resp.body).group(1))

        with pytest.raises(BadInput, match="adjudication-derived"):
            h.link(id=finding_id, target=f"pa{target_paper}", rel="contradicts")
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s",
                (finding_id, target_paper),
            ).fetchone()
        assert row is None

        out = h.link(id=finding_id, target=f"pa{target_paper}", rel="disputes")
        assert "linked finding" in out.body

        # Generic add_link shape: src=finding, dst=target (the REVERSE of
        # the hub evidence-edge direction paper->hub asserted above).
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT relation FROM links WHERE src_ref_id = %s AND dst_ref_id = %s",
                (finding_id, target_paper),
            ).fetchone()
        assert row is not None and row[0] == "disputes"


# ── edit(pick_candidate=...) — multi-candidate disambiguation ───────


class TestPickCandidate:
    """The ``edit(kind='finding', id=N, pick_candidate=...)`` verb.

    When the chase reaches a chunk citing multiple references it
    tags the finding ``STATUS:multi_candidate`` and writes one
    ``derived-from`` link per candidate with ``meta.candidate=true``.
    This verb promotes one, drops the others, replaces the chain's
    frontier with the picked target, and flips status back to
    ``tracing`` so the chase advances on the next pass.
    """

    def _seed_multi_candidate(
        self, store, *, candidate_keys: tuple[str, ...]
    ) -> tuple[int, list[int]]:
        """Seed a finding in the ``STATUS:multi_candidate`` shape.

        Returns ``(finding_ref_id, [candidate_ref_id, ...])``.
        """
        from precis.store.types import Tag

        # Source paper (the cite frontier) — the chase started here.
        _seed_paper(store, cite_key="source")
        h = _make_handler(store)
        resp = h.put(title="t", body="b", scope={}, cited_in="source")
        finding_id = int(_search(r"id=(\d+)", resp.body).group(1))

        # Plant candidate papers + their candidate links.
        candidate_ids: list[int] = []
        for ck in candidate_keys:
            cid = _seed_paper(store, cite_key=ck)
            candidate_ids.append(cid)
            store.add_link(
                src_ref_id=finding_id,
                dst_ref_id=cid,
                dst_pos=None,
                relation="derived-from",
                meta={"candidate": True},
            )

        # Flip status to multi_candidate (chase worker does this).
        store.add_tag(
            finding_id,
            Tag.closed("STATUS", "multi_candidate"),
            set_by="chase",
            replace_prefix=True,
        )
        return finding_id, candidate_ids

    def _status_value(self, store, ref_id: int) -> str | None:
        for t in store.tags_for(ref_id):
            if getattr(t, "namespace", None) == "closed" and t.prefix == "STATUS":
                return t.value
        return None

    def _outbound_derived_from(self, store, ref_id: int) -> list:
        return [
            link
            for link in store.links_for(
                ref_id, direction="out", relation="derived-from"
            )
        ]

    def test_pick_by_cite_key_promotes_and_drops_others(self, store) -> None:
        finding_id, cand_ids = self._seed_multi_candidate(
            store, candidate_keys=("miller23a", "fischer13", "wang2020state")
        )
        h = _make_handler(store)
        out = h.edit(id=finding_id, pick_candidate="fischer13")
        assert "picked candidate fischer13" in out.body

        # One outbound derived-from link remains (the original to
        # 'source' is gone — chain frontier was replaced — and the
        # picked candidate became the new frontier link).
        remaining = self._outbound_derived_from(store, finding_id)
        # We expect exactly the picked candidate + the original
        # source-paper link.
        dst_ids = sorted(link.dst_ref_id for link in remaining)
        # 'fischer13' candidate id is index 1.
        fischer_id = cand_ids[1]
        # The non-picked candidates are gone.
        assert cand_ids[0] not in dst_ids
        assert cand_ids[2] not in dst_ids
        # The picked one is present and no longer marked candidate.
        picked = [link for link in remaining if link.dst_ref_id == fischer_id]
        assert picked
        assert (picked[0].meta or {}).get("candidate") is None

        # Status flipped back to tracing.
        assert self._status_value(store, finding_id) == "tracing"

    def test_pick_by_ref_id(self, store) -> None:
        finding_id, cand_ids = self._seed_multi_candidate(
            store, candidate_keys=("a23", "b24")
        )
        h = _make_handler(store)
        out = h.edit(id=finding_id, pick_candidate=cand_ids[0])
        assert "picked candidate" in out.body
        # cand_ids[1] dropped; cand_ids[0] survived.
        dst_ids = {l.dst_ref_id for l in self._outbound_derived_from(store, finding_id)}
        assert cand_ids[0] in dst_ids
        assert cand_ids[1] not in dst_ids

    def test_unknown_candidate_rejected_with_options(self, store) -> None:
        finding_id, _ = self._seed_multi_candidate(
            store, candidate_keys=("known-a", "known-b")
        )
        h = _make_handler(store)
        with pytest.raises(BadInput) as exc:
            h.edit(id=finding_id, pick_candidate="nosuchcite")
        # Error names the available candidates so the agent can retry.
        opts = getattr(exc.value, "options", None) or []
        assert "known-a" in opts and "known-b" in opts

    def test_unknown_ref_id_rejected(self, store) -> None:
        finding_id, cand_ids = self._seed_multi_candidate(
            store, candidate_keys=("a23",)
        )
        h = _make_handler(store)
        with pytest.raises(BadInput, match="not in the candidate list"):
            h.edit(id=finding_id, pick_candidate=99999)

    def test_finding_without_candidates_rejected(self, store) -> None:
        """A finding not in ``STATUS:multi_candidate`` has no candidate
        links — picking is a category error, not a no-op."""
        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(title="t", body="b", scope={}, cited_in="miller23a")
        rid = int(_search(r"id=(\d+)", resp.body).group(1))
        with pytest.raises(BadInput, match="no candidate links"):
            h.edit(id=rid, pick_candidate="anything")

    def test_chain_frontier_replaced_with_picked_target(self, store) -> None:
        finding_id, cand_ids = self._seed_multi_candidate(
            store, candidate_keys=("a", "b")
        )
        h = _make_handler(store)
        h.edit(id=finding_id, pick_candidate="a")
        ref = store.get_ref(kind="finding", id=finding_id)
        chain = (ref.meta or {}).get("chain") or []
        # The frontier (last hop) now points at the picked target.
        assert chain[-1]["ref_id"] == cand_ids[0]

    def test_pick_candidate_required(self, store) -> None:
        finding_id, _ = self._seed_multi_candidate(store, candidate_keys=("a", "b"))
        h = _make_handler(store)
        with pytest.raises(BadInput, match="requires pick_candidate"):
            h.edit(id=finding_id)

    def test_id_required(self, store) -> None:
        h = _make_handler(store)
        with pytest.raises(BadInput, match="requires id"):
            h.edit(pick_candidate="x")

    def test_pick_by_pub_id(self, store) -> None:
        """``id=`` accepts the agent-facing pub_id as well as a ref_id."""
        finding_id, cand_ids = self._seed_multi_candidate(
            store, candidate_keys=("a", "b")
        )
        ref = store.get_ref(kind="finding", id=finding_id)
        pub_id = (ref.meta or {})["pub_id"]
        h = _make_handler(store)
        out = h.edit(id=pub_id, pick_candidate="a")
        assert "picked candidate a" in out.body

    def test_pick_candidate_path_unaffected_by_title_routing(self, store) -> None:
        """Sanity: adding the ``title=`` retitle door doesn't disturb the
        pre-existing pick_candidate path when ``title`` isn't passed."""
        finding_id, cand_ids = self._seed_multi_candidate(
            store, candidate_keys=("a", "b")
        )
        h = _make_handler(store)
        out = h.edit(id=finding_id, pick_candidate="a")
        assert "picked candidate a" in out.body

    def _candidate_state(self, store, ref_id: int) -> list[tuple]:
        return sorted(
            (link.id, link.dst_ref_id, (link.meta or {}).get("candidate"))
            for link in self._outbound_derived_from(store, ref_id)
        )

    def test_finding_edit_dry_run_previews_pick_and_does_not_write(self, store) -> None:
        """``dry_run=True`` on a pick names the picked and the dropped
        candidates and writes nothing: the candidate links, ``meta.chain``
        and STATUS read the same afterwards (gr690809)."""
        finding_id, _ = self._seed_multi_candidate(
            store, candidate_keys=("miller23a", "fischer13", "wang2020state")
        )
        links_before = self._candidate_state(store, finding_id)
        meta_before = store.get_ref(kind="finding", id=finding_id).meta
        h = _make_handler(store)

        out = h.edit(id=finding_id, pick_candidate="fischer13", dry_run=True)

        assert "dry-run" in out.body and "nothing written" in out.body
        assert "would pick candidate fischer13" in out.body
        dropped = next(
            line for line in out.body.splitlines() if line.startswith("would drop")
        )
        assert "miller23a" in dropped and "wang2020state" in dropped
        assert "fischer13" not in dropped
        assert "STATUS:multi_candidate -> STATUS:tracing" in out.body
        assert "## Dependants" in out.body

        assert self._candidate_state(store, finding_id) == links_before
        assert [flag for _, _, flag in links_before].count(True) == 3
        assert store.get_ref(kind="finding", id=finding_id).meta == meta_before
        assert self._status_value(store, finding_id) == "multi_candidate"

    def test_dry_run_runs_the_candidate_validation(self, store) -> None:
        """The preview refuses what the real pick refuses — an unknown
        candidate still names the options."""
        finding_id, _ = self._seed_multi_candidate(
            store, candidate_keys=("known-a", "known-b")
        )
        links_before = self._candidate_state(store, finding_id)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="no candidate matches") as exc:
            h.edit(id=finding_id, pick_candidate="nosuchcite", dry_run=True)
        opts = getattr(exc.value, "options", None) or []
        assert "known-a" in opts and "known-b" in opts
        assert self._candidate_state(store, finding_id) == links_before

    def test_dry_run_then_real_pick_matches_the_preview(self, store) -> None:
        finding_id, cand_ids = self._seed_multi_candidate(
            store, candidate_keys=("a23", "b24")
        )
        h = _make_handler(store)
        preview = h.edit(id=finding_id, pick_candidate=cand_ids[0], dry_run=True)
        assert "would pick candidate a23" in preview.body
        assert "would drop 1 other candidate(s): b24" in preview.body
        assert "chain frontier: source -> a23" in preview.body

        h.edit(id=finding_id, pick_candidate=cand_ids[0])

        dst_ids = {l.dst_ref_id for l in self._outbound_derived_from(store, finding_id)}
        assert cand_ids[0] in dst_ids and cand_ids[1] not in dst_ids
        ref = store.get_ref(kind="finding", id=finding_id)
        assert (ref.meta or {})["chain"][-1]["ref_id"] == cand_ids[0]
        assert self._status_value(store, finding_id) == "tracing"


# ── edit(pick_candidate='self') — dead_chain close-out on a held paper ──


class TestPickCandidateSelf:
    """``pick_candidate='self'`` closes out a ``STATUS:dead_chain``
    finding whose frontier paper is fetched and held — the audit's
    fi43710/fi43706/fi262716/fi262829/fi192879 shape: the chase parked
    them dead (``meta.dead_reason``) while the frontier paper's own
    chunks were already in the corpus. The verb links the finding
    ``derived-from`` that paper, records the caller's ``reason=``, runs
    the chase's chain-snapshot pass (``primary_cite_key`` /
    ``via_cite_keys`` / ``caveats`` / ``card_combined`` re-emit), and
    flips ``dead_chain -> established``."""

    def _seed_dead_chain(self, store, *, held: bool = True) -> tuple[int, int]:
        """A finding parked ``STATUS:dead_chain`` whose chain frontier is
        a paper ref — ``held`` controls whether that paper carries body
        chunks (the fi43710 shape) or is still a bare stub. Returns
        ``(finding_ref_id, paper_ref_id)``."""
        from precis.store.types import Tag

        paper_id = _seed_paper(store, cite_key="heldpaper")
        if not held:
            with store.pool.connection() as conn:
                conn.execute("DELETE FROM chunks WHERE ref_id = %s", (paper_id,))
        h = _make_handler(store)
        resp = h.put(title="t", body="b", scope={}, cited_in="heldpaper")
        finding_id = int(_search(r"id=(\d+)", resp.body).group(1))
        store.add_tag(
            finding_id,
            Tag.closed("STATUS", "dead_chain"),
            set_by="chase",
            replace_prefix=True,
        )
        store.update_ref(finding_id, meta_patch={"dead_reason": "no_resolvable_cite"})
        return finding_id, paper_id

    def _status_value(self, store, ref_id: int) -> str | None:
        for t in store.tags_for(ref_id):
            if getattr(t, "namespace", None) == "closed" and t.prefix == "STATUS":
                return t.value
        return None

    def _meta(self, store, ref_id: int) -> dict:
        ref = store.get_ref(kind="finding", id=ref_id)
        assert ref is not None
        return dict(ref.meta or {})

    def test_close_out_establishes_against_held_paper(self, store) -> None:
        fid, paper_id = self._seed_dead_chain(store)
        h = _make_handler(store)
        out = h.edit(
            id=fid,
            pick_candidate="self",
            reason="held paper chunk supports the claim; dead_chain stale",
        )
        assert "closed out" in out.body
        assert self._status_value(store, fid) == "established"

        meta = self._meta(store, fid)
        assert meta["close_out"] == "self"
        assert meta["close_out_reason"] == (
            "held paper chunk supports the claim; dead_chain stale"
        )
        # The chain-snapshot pass stamped the primary cite key.
        assert meta["primary_cite_key"] == "heldpaper"
        assert meta["via_cite_keys"] == []
        # chase._clear_dead_reason drops the stale marker on the live transition.
        assert "dead_reason" not in meta

        # Terminal derived-from edge to the held paper.
        derived = [
            l
            for l in store.links_for(fid, direction="out", relation="derived-from")
            if l.dst_ref_id == paper_id
        ]
        assert derived
        assert (derived[0].meta or {}).get("candidate") is None

        # card_combined re-emitted with the primary marker.
        with store.pool.connection() as conn:
            card = conn.execute(
                "SELECT text FROM chunks WHERE ref_id = %s AND ord = -1", (fid,)
            ).fetchone()
        assert card is not None
        assert "primary=heldpaper" in card[0]

    def test_close_out_without_reason_still_works(self, store) -> None:
        fid, _ = self._seed_dead_chain(store)
        h = _make_handler(store)
        out = h.edit(id=fid, pick_candidate="self")
        assert "closed out" in out.body
        meta = self._meta(store, fid)
        assert meta["close_out"] == "self"
        assert "close_out_reason" not in meta

    def test_drops_lingering_candidate_links(self, store) -> None:
        fid, paper_id = self._seed_dead_chain(store)
        other = _seed_paper(store, cite_key="straycandidate")
        store.add_link(
            src_ref_id=fid,
            dst_ref_id=other,
            dst_pos=None,
            relation="derived-from",
            meta={"candidate": True},
        )
        h = _make_handler(store)
        h.edit(id=fid, pick_candidate="self", reason="held paper settles it")
        links = store.links_for(fid, direction="out", relation="derived-from")
        assert all((l.meta or {}).get("candidate") is not True for l in links)
        assert other not in {l.dst_ref_id for l in links}
        assert paper_id in {l.dst_ref_id for l in links}

    def test_refuses_when_not_dead_chain(self, store) -> None:
        _seed_paper(store, cite_key="heldpaper")
        h = _make_handler(store)
        resp = h.put(title="t", body="b", scope={}, cited_in="heldpaper")
        fid = int(_search(r"id=(\d+)", resp.body).group(1))
        with pytest.raises(BadInput, match="not STATUS:dead_chain"):
            h.edit(id=fid, pick_candidate="self", reason="x")

    def test_refuses_when_frontier_paper_not_held(self, store) -> None:
        fid, _ = self._seed_dead_chain(store, held=False)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="no .*body chunks"):
            h.edit(id=fid, pick_candidate="self", reason="x")
        assert self._status_value(store, fid) == "dead_chain"

    def test_refuses_on_empty_chain(self, store) -> None:
        fid, _ = self._seed_dead_chain(store)
        store.update_ref(fid, meta_patch={"chain": []})
        h = _make_handler(store)
        with pytest.raises(BadInput, match="empty meta.chain"):
            h.edit(id=fid, pick_candidate="self", reason="x")

    def test_reason_rejected_without_self_pick(self, store) -> None:
        fid, _ = self._seed_dead_chain(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="reason= applies"):
            h.edit(id=fid, pick_candidate="miller23a", reason="x")
        with pytest.raises(BadInput, match="reason= applies"):
            h.edit(id=fid, reason="x")

    def test_blank_reason_rejected(self, store) -> None:
        fid, _ = self._seed_dead_chain(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="must be non-empty"):
            h.edit(id=fid, pick_candidate="self", reason="   ")

    def test_dry_run_rejected(self, store) -> None:
        """The close-out has no preview (its result comes out of the chain
        snapshot), so ``dry_run`` refuses rather than applying."""
        fid, _ = self._seed_dead_chain(store)
        meta_before = self._meta(store, fid)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="does not support dry_run"):
            h.edit(id=fid, pick_candidate="self", reason="x", dry_run=True)
        assert self._status_value(store, fid) == "dead_chain"
        assert self._meta(store, fid) == meta_before


# ── edit(title=...) — retitle a TAPROOT:claim hub ────────────────────


class TestRetitleHub:
    """``edit(kind='finding', id=<hub>, title=…)`` routes through
    ``taproot/hub.py::refine_claim_sentence`` for a claim hub; a plain
    finding has no title-edit door."""

    def _finding_body(self, store, ref_id: int) -> str | None:
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT text FROM chunks WHERE ref_id = %s AND ord = 0 "
                "AND chunk_kind = 'finding_body'",
                (ref_id,),
            ).fetchone()
        return row[0] if row else None

    def test_retitle_hub_updates_title_and_body(self, store) -> None:
        hub = mint_hub(
            store,
            CanonicalClaim(
                sentence="Pd/C catalyzes Suzuki coupling at RT.",
                scope={"material": "Pd/C"},
            ),
        )
        h = _make_handler(store)
        new_sentence = "Pd/C reliably catalyzes Suzuki coupling of aryl halides at RT."

        out = h.edit(id=hub, title=new_sentence)

        assert f"retitled claim hub fi{hub}" in out.body
        ref = store.get_ref(kind="finding", id=hub)
        assert ref.title == new_sentence
        assert self._finding_body(store, hub) == new_sentence

    @pytest.mark.parametrize("rescope", [False, True])
    def test_retitle_with_writer_attribution(self, store: Store, rescope: bool) -> None:
        """gr715597: title attribution must pass the scope-only edit door."""
        hub = mint_hub(
            store, CanonicalClaim(sentence="Original claim wording.", scope={})
        )
        annotation = {
            "model": "gpt-6-astra",
            "prompt_version": "2",
            "run_id": "test-run",
            "why": "Add the measured method.",
        }
        meta: dict[str, Any] = dict(annotation)
        if rescope:
            meta["scope"] = {"material": "Pd/C"}
        handler = _make_handler(store)
        for forbidden in ("source", "claim_type"):
            with pytest.raises(BadInput):
                handler.edit(
                    id=hub,
                    title="TEM measures Pd particles.",
                    meta={**meta, forbidden: "unsupported"},
                )
        handler.edit(id=hub, title="TEM measures Pd particles.", meta=meta)
        ref = store.get_ref(kind="finding", id=hub)
        assert ref is not None
        assert ref.title == "TEM measures Pd particles."
        assert self._finding_body(store, hub) == ref.title
        assert all(ref.meta[k] == v for k, v in annotation.items())
        assert ref.meta["scope"] == ({"material": "Pd/C"} if rescope else {})

    def test_unchanged_retitle_preserves_writer_attribution(self, store: Store) -> None:
        hub = mint_hub(
            store, CanonicalClaim(sentence="Original claim wording.", scope={})
        )
        handler = _make_handler(store)
        sentence = "TEM measures Pd particles."
        handler.edit(id=hub, title=sentence, meta={"model": "original-writer"})

        handler.edit(id=hub, title=sentence, meta={"model": "later-writer"})

        ref = store.get_ref(kind="finding", id=hub)
        assert ref is not None
        assert ref.meta["model"] == "original-writer"

    @pytest.mark.parametrize("value", [{"name": "writer"}, ["writer"], 1, None])
    def test_retitle_rejects_non_string_writer_value(
        self, store: Store, value: Any
    ) -> None:
        hub = mint_hub(
            store, CanonicalClaim(sentence="Original claim wording.", scope={})
        )
        handler = _make_handler(store)
        with pytest.raises(BadInput, match=r"meta\['model'\] must be a string"):
            handler.edit(
                id=hub, title="TEM measures Pd particles.", meta={"model": value}
            )
        ref = store.get_ref(kind="finding", id=hub)
        assert ref is not None
        assert ref.title == "Original claim wording."
        assert "model" not in ref.meta

    def test_retitle_hub_by_pub_id(self, store) -> None:
        hub = mint_hub(
            store, CanonicalClaim(sentence="Original claim wording.", scope={})
        )
        with store.pool.connection() as conn:
            pub_id = conn.execute(
                "SELECT id_value FROM ref_identifiers "
                "WHERE ref_id = %s AND id_kind = 'pub_id'",
                (hub,),
            ).fetchone()[0]
        h = _make_handler(store)

        out = h.edit(id=pub_id, title="Reworded claim wording.")
        assert f"retitled claim hub fi{hub}" in out.body

    def test_retitle_hub_collision_raises_bad_input(self, store) -> None:
        hub = mint_hub(
            store, CanonicalClaim(sentence="First claim sentence.", scope={})
        )
        mint_hub(store, CanonicalClaim(sentence="Second claim sentence.", scope={}))
        h = _make_handler(store)

        with pytest.raises(BadInput, match="dedup/merge candidate"):
            h.edit(
                id=hub,
                title="Second claim sentence.",
                meta={"model": "gpt-6-astra"},
            )
        ref = store.get_ref(kind="finding", id=hub)
        assert ref.title == "First claim sentence."
        assert "model" not in ref.meta

    def test_retitle_non_hub_finding_rejected(self, store) -> None:
        """A plain chase finding has no ``edit(title=…)`` door."""
        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(title="t", body="b", cited_in="miller23a")
        finding_id = int(_search(r"id=(\d+)", resp.body).group(1))

        with pytest.raises(BadInput, match="TAPROOT:claim"):
            h.edit(id=finding_id, title="a new title")

        # Untouched.
        ref = store.get_ref(kind="finding", id=finding_id)
        assert ref.title == "t"

    def test_retitle_requires_id(self, store) -> None:
        h = _make_handler(store)
        with pytest.raises(BadInput, match="requires id"):
            h.edit(title="a new title")

    def test_retitle_reraises_badinput_with_next(self, store, monkeypatch) -> None:
        """gr515473: BadInput is a ValueError — the ``except ValueError``
        wrap (a pub_id collision is reviewer-actionable) must not swallow
        a refine_claim_sentence BadInput and drop its next=."""
        hub = mint_hub(store, CanonicalClaim(sentence="Claim sentence.", scope={}))
        bomb = BadInput("hub refused", next="the way out")

        def _boom(*a: Any, **k: Any) -> Any:
            raise bomb

        monkeypatch.setattr(taproot_hub, "refine_claim_sentence", _boom)
        h = _make_handler(store)
        with pytest.raises(BadInput) as exc:
            h.edit(id=hub, title="Reworded claim sentence.")
        assert exc.value is bomb

    def test_retitle_retries_through_lock_contention(self, store, monkeypatch) -> None:
        """gr716316: a lock timeout on the retitle's own transaction retries
        in-process — contention from a concurrent read pass must not cost
        the caller the rename."""
        hub = mint_hub(
            store, CanonicalClaim(sentence="Claim under contention.", scope={})
        )
        real_tx = store.tx
        attempts = {"n": 0, "contended": 0}

        def contended_tx() -> Any:
            attempts["n"] += 1
            if attempts["contended"] < 2:
                attempts["contended"] += 1
                raise LockNotAvailable("could not obtain lock")
            return real_tx()

        monkeypatch.setattr(store, "tx", contended_tx)
        monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
        h = _make_handler(store)
        out = h.edit(id=hub, title="Claim reworded after contention.")
        assert f"retitled claim hub fi{hub}" in out.body
        assert attempts["contended"] == 2
        assert attempts["n"] > attempts["contended"]
        assert store.get_ref(kind="finding", id=hub).title == (
            "Claim reworded after contention."
        )

    def test_retitle_lock_exhaustion_refuses_with_next(
        self, store, monkeypatch
    ) -> None:
        """A lock that outlasts the retry budget refuses ``Upstream`` with a
        ``next=`` naming the retry — not the bare psycopg error."""

        def always_locked() -> Any:
            raise LockNotAvailable("still locked")

        hub = mint_hub(store, CanonicalClaim(sentence="Locked claim.", scope={}))
        monkeypatch.setattr(store, "tx", always_locked)
        monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
        h = _make_handler(store)
        with pytest.raises(Upstream) as excinfo:
            h.edit(id=hub, title="Never lands.")
        assert excinfo.value.next is not None
        assert "retry" in excinfo.value.next
        assert store.get_ref(kind="finding", id=hub).title == "Locked claim."


# ── edit(meta={'scope': …}) — rescope a TAPROOT:claim hub ────────────


class TestRescopeHub:
    """``edit(kind='finding', id=<hub>, meta={'scope': …})`` routes through
    ``refine_claim_sentence(scope=…)`` — a scope edit is an identity edit
    (scope is in the pub_id hash), so the old pub_id is kept as an alias."""

    def _pub_ids(self, store, ref_id: int) -> set[str]:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT id_value FROM ref_identifiers "
                "WHERE ref_id = %s AND id_kind = 'pub_id'",
                (ref_id,),
            ).fetchall()
        return {r[0] for r in rows}

    def _mint(self, store, scope=None, sentence="Pd/C catalyzes Suzuki coupling."):
        return mint_hub(
            store,
            CanonicalClaim(
                sentence=sentence,
                scope={"material": "Pd/C", "method": "corannulene bowls"}
                if scope is None
                else scope,
            ),
        )

    def test_rescope_replaces_scope_and_keeps_old_pub_id_alias(self, store) -> None:
        hub = self._mint(store)
        (old_pub,) = self._pub_ids(store, hub)
        h = _make_handler(store)

        out = h.edit(id=hub, meta={"scope": {"material": "Pd/C"}})

        assert f"rescoped claim hub fi{hub}" in out.body
        ref = store.get_ref(kind="finding", id=hub)
        # replaced, not merged: the stale `method` key is gone.
        assert ref.meta["scope"] == {"material": "Pd/C"}
        pubs = self._pub_ids(store, hub)
        assert len(pubs) == 2 and old_pub in pubs
        (new_pub,) = pubs - {old_pub}
        # both pub_ids resolve to the hub; title untouched.
        for pid in (old_pub, new_pub):
            h.edit(id=pid, meta={"scope": {"material": "Pd/C"}})
        assert ref.title == "Pd/C catalyzes Suzuki coupling."

    def test_rescope_with_title_is_one_call(self, store) -> None:
        hub = self._mint(store)
        h = _make_handler(store)
        out = h.edit(
            id=hub,
            title="Pd/C reliably catalyzes Suzuki coupling.",
            meta={"scope": {"material": "Pd/C"}},
        )
        ref = store.get_ref(kind="finding", id=hub)
        assert ref.title == "Pd/C reliably catalyzes Suzuki coupling."
        assert ref.meta["scope"] == {"material": "Pd/C"}
        assert "new: Pd/C reliably" in out.body
        assert len(self._pub_ids(store, hub)) == 2

    def test_rescope_retries_through_lock_contention(self, store, monkeypatch) -> None:
        """The rescope door runs the same write through
        ``refine_claim_sentence`` and gets the same retry (gr716316)."""
        hub = self._mint(store)
        real_tx = store.tx
        attempts = {"n": 0}

        def contended_tx() -> Any:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise LockNotAvailable("could not obtain lock")
            return real_tx()

        monkeypatch.setattr(store, "tx", contended_tx)
        monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
        h = _make_handler(store)
        out = h.edit(id=hub, meta={"scope": {"material": "Pd/C"}})
        assert f"rescoped claim hub fi{hub}" in out.body
        assert attempts["n"] == 2
        assert store.get_ref(kind="finding", id=hub).meta["scope"] == {
            "material": "Pd/C"
        }

    def test_empty_dict_clears_scope(self, store) -> None:
        hub = self._mint(store)
        h = _make_handler(store)
        out = h.edit(id=hub, meta={"scope": {}})
        assert store.get_ref(kind="finding", id=hub).meta["scope"] == {}
        assert "lint" not in out.body  # a deliberate clear is not nagged

    def test_rescope_retry_preserves_concurrent_retitle(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr716316: replay scope intent, never the pre-retry title snapshot."""
        hub = self._mint(store)
        real_refine = taproot_hub.refine_claim_sentence
        attempts = 0
        title = "Pd/C selectively catalyzes Suzuki coupling."

        def contended_refine(*a: Any, **kw: Any) -> Any:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                real_refine(store, hub, title)
                raise LockNotAvailable("concurrent retitle committed")
            return real_refine(*a, **kw)

        monkeypatch.setattr(taproot_hub, "refine_claim_sentence", contended_refine)
        monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
        _make_handler(store).edit(id=hub, meta={"scope": {}})
        ref = store.get_ref(kind="finding", id=hub)
        assert attempts == 2
        assert ref.title == title
        assert ref.meta["scope"] == {}
        from precis.identity import make_taproot_hub_paper_id

        assert make_pub_id(make_taproot_hub_paper_id(title, {})) in self._pub_ids(
            store, hub
        )
        with store.pool.connection() as conn:
            body = conn.execute(
                "SELECT text FROM chunks WHERE ref_id = %s AND ord = 0",
                (hub,),
            ).fetchone()
        assert body == (title,)

    def test_retitle_retry_keeps_writer_attribution(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr716316: a retried retitle forwards the writer attribution."""
        hub = self._mint(store)
        real_refine = taproot_hub.refine_claim_sentence
        attempts = 0

        def contended_refine(*a: Any, **kw: Any) -> Any:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise LockNotAvailable("held by a read pass")
            return real_refine(*a, **kw)

        monkeypatch.setattr(taproot_hub, "refine_claim_sentence", contended_refine)
        monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
        _make_handler(store).edit(
            id=hub, title="Retried claim.", meta={"model": "m-1", "why": "retry"}
        )
        ref = store.get_ref(kind="finding", id=hub)
        assert attempts == 2
        assert ref.title == "Retried claim."
        assert ref.meta["model"] == "m-1"
        assert ref.meta["why"] == "retry"

    @pytest.mark.parametrize("error", [LockNotAvailable, DeadlockDetected])
    @pytest.mark.parametrize(
        "edit_kw", [{"meta": {"scope": {}}}, {"title": "New claim."}]
    )
    def test_batch_contention_aborts_without_item_retry(
        self,
        store: Any,
        monkeypatch: pytest.MonkeyPatch,
        error: type[Exception],
        edit_kw: dict[str, Any],
    ) -> None:
        """A later lock failure must roll back earlier edits without sleeping."""
        first = self._mint(store)
        second = self._mint(store, sentence="Another catalytic claim.")
        before_pubs = self._pub_ids(store, first)
        real_refine = taproot_hub.refine_claim_sentence
        calls: list[int] = []

        def contended_refine(s: Any, rid: int, *a: Any, **kw: Any) -> Any:
            calls.append(rid)
            if rid == second:
                raise error("later batch item locked")
            return real_refine(s, rid, *a, **kw)

        def no_sleep(_seconds: float) -> None:
            pytest.fail("per-item retry retained earlier batch locks")

        monkeypatch.setattr(taproot_hub, "refine_claim_sentence", contended_refine)
        monkeypatch.setattr(db_retry.time, "sleep", no_sleep)
        with pytest.raises(Upstream, match="rolled back") as exc:
            _make_handler(store).edit(id=[first, second], **edit_kw)
        assert "entire atomic request" in (exc.value.next or "")
        assert calls == [first, second]
        assert store.get_ref(kind="finding", id=first).meta["scope"] != {}
        assert (
            store.get_ref(kind="finding", id=first).title
            == "Pd/C catalyzes Suzuki coupling."
        )
        assert self._pub_ids(store, first) == before_pubs

    def test_dry_run_previews_and_writes_nothing(self, store) -> None:
        hub = self._mint(store)
        before_pubs = self._pub_ids(store, hub)
        before = store.get_ref(kind="finding", id=hub)
        h = _make_handler(store)

        out = h.edit(id=hub, meta={"scope": {"material": "Pd/C"}}, dry_run=True)

        assert "dry-run" in out.body and "nothing written" in out.body
        assert "'method': 'corannulene bowls'" in out.body  # old scope shown
        (old_pub,) = before_pubs
        assert f"pub_id: {old_pub} ->" in out.body
        after = store.get_ref(kind="finding", id=hub)
        assert after.meta == before.meta and after.title == before.title
        assert self._pub_ids(store, hub) == before_pubs

    def test_rescope_reraises_badinput_with_next(self, store, monkeypatch) -> None:
        """gr515473: BadInput is a ValueError — the ``except ValueError``
        wrap must not swallow a refine_claim_sentence BadInput and drop
        its next=."""
        hub = self._mint(store)
        bomb = BadInput("hub refused", next="the way out")

        def _boom(*a: Any, **k: Any) -> Any:
            raise bomb

        monkeypatch.setattr(taproot_hub, "refine_claim_sentence", _boom)
        h = _make_handler(store)
        with pytest.raises(BadInput) as exc:
            h.edit(id=hub, meta={"scope": {"material": "Pd/C"}})
        assert exc.value is bomb

    def test_non_scope_meta_key_rejected(self, store) -> None:
        hub = self._mint(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="accepts only"):
            h.edit(id=hub, meta={"scope": {}, "source": "x"})
        with pytest.raises(BadInput, match="accepts only"):
            h.edit(id=hub, meta={"source": "x"})

    def test_scope_must_be_str_to_str_dict(self, store) -> None:
        hub = self._mint(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="dict of str -> str"):
            h.edit(id=hub, meta={"scope": "material=Pd"})
        with pytest.raises(BadInput, match="dict of str -> str"):
            h.edit(id=hub, meta={"scope": {"material": 3}})

    def test_free_text_value_warns_like_mint_not_refused(self, store) -> None:
        hub = self._mint(store)
        h = _make_handler(store)
        prose = "palladium on carbon used for the coupling of aryl halides"
        out = h.edit(id=hub, meta={"scope": {"material": prose, "bogus": "x"}})
        assert "scope-free-text" in out.body
        assert "scope-unknown-key" in out.body
        assert store.get_ref(kind="finding", id=hub).meta["scope"]["material"] == prose

    def test_exclusive_with_other_ops(self, store) -> None:
        hub = self._mint(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="exactly one"):
            h.edit(id=hub, meta={"scope": {}}, unacquirable_note="why")
        with pytest.raises(BadInput, match="exactly one"):
            h.edit(id=hub, meta={"scope": {}}, pick_candidate="x")

    def test_non_hub_finding_rejected(self, store) -> None:
        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(title="t", body="b", cited_in="miller23a")
        finding_id = int(_search(r"id=(\d+)", resp.body).group(1))
        with pytest.raises(BadInput, match="TAPROOT:claim"):
            h.edit(id=finding_id, meta={"scope": {"material": "x"}})
        with pytest.raises(BadInput, match="TAPROOT:claim"):
            h.edit(id=finding_id, meta={"scope": {"material": "x"}}, dry_run=True)

    def test_requires_id(self, store) -> None:
        h = _make_handler(store)
        with pytest.raises(BadInput, match="requires id"):
            h.edit(meta={"scope": {}})

    def test_pub_id_collision_with_another_hub_raises(self, store) -> None:
        hub = self._mint(store, scope={"material": "A"})
        other = self._mint(store, scope={"material": "B"})
        h = _make_handler(store)
        before = store.get_ref(kind="finding", id=hub).meta

        with pytest.raises(BadInput, match="dedup/merge candidate"):
            h.edit(id=hub, meta={"scope": {"material": "B"}})
        with pytest.raises(BadInput, match="dedup/merge candidate"):
            h.edit(id=hub, meta={"scope": {"material": "B"}}, dry_run=True)

        assert store.get_ref(kind="finding", id=hub).meta == before
        assert other != hub


# ── edit(unacquirable_note=...) — trust-surfaces override write path ──


class TestUnacquirableOverride:
    """``edit(kind='finding', id=N, unacquirable_note=...)`` — writes
    ``meta.unacquirable_override`` (the trust-surfaces override door).
    Settable pre-emptively on any lifecycle status."""

    def _seed_finding(self, store) -> int:
        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(title="t", body="b", scope={}, cited_in="miller23a")
        return int(_search(r"id=(\d+)", resp.body).group(1))

    def test_happy_path_sets_override(self, store) -> None:
        finding_id = self._seed_finding(store)
        h = _make_handler(store)
        out = h.edit(id=finding_id, unacquirable_note="print-only 1962 monograph")
        assert "recorded unacquirable override" in out.body
        assert "print-only 1962 monograph" in out.body

        ref = store.get_ref(kind="finding", id=finding_id)
        override = (ref.meta or {}).get("unacquirable_override")
        assert override is not None
        assert override["note"] == "print-only 1962 monograph"
        assert override["by"] == "agent"
        assert override["at"]  # server-stamped, non-empty
        # omitted unacquirable_mode defaults to 'vouched' (✍) — matches how
        # a legacy no-mode override reads on the way in.
        assert override["mode"] == "vouched"

    def test_mode_abstract_sets_mode(self, store) -> None:
        finding_id = self._seed_finding(store)
        h = _make_handler(store)
        out = h.edit(
            id=finding_id,
            unacquirable_note="abstract states the figure",
            unacquirable_mode="abstract",
        )
        assert "Ⓐ" in out.body
        ref = store.get_ref(kind="finding", id=finding_id)
        override = (ref.meta or {}).get("unacquirable_override")
        assert override is not None
        assert override["mode"] == "abstract"
        assert override["note"] == "abstract states the figure"

    def test_invalid_mode_rejected(self, store) -> None:
        finding_id = self._seed_finding(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="unacquirable_mode"):
            h.edit(id=finding_id, unacquirable_note="why", unacquirable_mode="bogus")

    def test_mode_without_note_rejected(self, store) -> None:
        finding_id = self._seed_finding(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="unacquirable_note"):
            h.edit(id=finding_id, unacquirable_mode="abstract")

    def test_settable_on_any_status_preemptively(self, store) -> None:
        """Still STATUS:tracing (the chase hasn't given up yet) — the
        override is allowed pre-emptively, not gated to dead_chain."""
        finding_id = self._seed_finding(store)
        h = _make_handler(store)
        h.edit(id=finding_id, unacquirable_note="known print-only up front")
        ref = store.get_ref(kind="finding", id=finding_id)
        assert (ref.meta or {}).get("unacquirable_override") is not None

    def test_empty_note_rejected(self, store) -> None:
        finding_id = self._seed_finding(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="non-empty unacquirable_note"):
            h.edit(id=finding_id, unacquirable_note="   ")

    def test_both_kwargs_rejected(self, store) -> None:
        finding_id = self._seed_finding(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="exactly one of"):
            h.edit(id=finding_id, pick_candidate="x", unacquirable_note="why")

    def test_render_shows_override(self, store) -> None:
        finding_id = self._seed_finding(store)
        h = _make_handler(store)
        h.edit(id=finding_id, unacquirable_note="print-only 1962 monograph")
        out = h.get(id=finding_id)
        assert "unacquirable override: print-only 1962 monograph" in out.body
        assert "by agent" in out.body


# ── retraction propagation into findings ────────────────────────────


class TestRetractionPropagation:
    """When a paper on a finding's chain is retracted, the finding
    re-grades: STATUS:tracing, meta.retraction_caveats appended,
    human_verified_at cleared, and a ref_events row recorded so
    ``view='log'`` shows why."""

    def _seed_established_finding_with_chain(
        self, store, *, primary_cite: str = "fischer13"
    ) -> tuple[int, int]:
        """Seed a paper, then a finding whose chain landed at it.

        Returns ``(finding_ref_id, primary_paper_ref_id)``.
        """
        from precis.store.types import Tag

        primary_id = _seed_paper(store, cite_key=primary_cite)
        h = _make_handler(store)
        resp = h.put(title="t", body="b", scope={}, cited_in=primary_cite)
        finding_id = int(_search(r"id=(\d+)", resp.body).group(1))

        # Simulate post-chase state: meta carries primary_cite_key
        # + chain points at the primary; STATUS flipped to
        # established; human_verified_at stamped.
        store.update_ref(
            finding_id,
            meta_patch={
                "primary_cite_key": primary_cite,
                "via_cite_keys": [],
                "chain": [{"ref_id": primary_id, "chunk_id": None, "ord": 0}],
            },
        )
        store.add_tag(
            finding_id,
            Tag.closed("STATUS", "established"),
            set_by="chase",
            replace_prefix=True,
        )
        store.set_human_verified(finding_id, by="owner", note="reviewed")
        return finding_id, primary_id

    def _status_value(self, store, ref_id: int) -> str | None:
        for t in store.tags_for(ref_id):
            if getattr(t, "namespace", None) == "closed" and t.prefix == "STATUS":
                return t.value
        return None

    def test_retraction_regrades_established_finding(self, store) -> None:
        """Retracting the primary paper flips the finding back to
        tracing, appends a caveat record, and clears the human
        verification stamp."""
        finding_id, primary_id = self._seed_established_finding_with_chain(store)
        # Sanity: starting state is established + verified.
        assert self._status_value(store, finding_id) == "established"

        n = store.set_retraction_status(
            primary_id,
            status="retracted",
            reason="data fabrication",
            url="https://retractionwatch.com/abc",
        )
        assert n == 1

        # Status flipped back.
        assert self._status_value(store, finding_id) == "tracing"
        # Caveat record appended to meta.
        ref = store.get_ref(kind="finding", id=finding_id)
        assert ref is not None
        caveats = (ref.meta or {}).get("retraction_caveats") or []
        assert len(caveats) == 1
        c = caveats[0]
        assert c["ref_id"] == primary_id
        assert c["handle"] == "fischer13"
        assert c["reason"] == "data fabrication"
        # Human verification cleared.
        assert ref.human_verified_at is None
        assert ref.human_verified_by is None
        assert ref.human_verified_note is None

    def test_retraction_emits_ref_events_audit_row(self, store) -> None:
        finding_id, primary_id = self._seed_established_finding_with_chain(store)
        store.set_retraction_status(primary_id, status="retracted", reason="x")

        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT source, event, payload FROM ref_events "
                "WHERE ref_id = %s ORDER BY event_id DESC LIMIT 1",
                (finding_id,),
            ).fetchone()
        assert row is not None
        source, event, payload = row
        assert source == "retraction_propagation"
        assert event == "regraded_to_tracing"
        assert payload["ref_id"] == primary_id

    def test_unaffected_finding_is_untouched(self, store) -> None:
        """A finding whose chain doesn't include the retracted ref
        stays put — no spurious caveats, no status changes."""
        # Finding A cites fischer13.
        finding_a, _primary_a = self._seed_established_finding_with_chain(
            store, primary_cite="fischer13"
        )
        # Finding B cites a different paper.
        _seed_paper(store, cite_key="otherprimary")
        h = _make_handler(store)
        resp = h.put(title="other", body="b2", scope={}, cited_in="otherprimary")
        finding_b = int(_search(r"id=(\d+)", resp.body).group(1))

        # Retract finding A's primary. B must stay tracing-default
        # but with no caveats.
        primary_a_id = store.get_ref(kind="paper", id="fischer13").id
        n = store.set_retraction_status(primary_a_id, status="retracted", reason="r")
        assert n == 1  # only A regrades

        ref_b = store.get_ref(kind="finding", id=finding_b)
        assert (ref_b.meta or {}).get("retraction_caveats") is None
        # A re-graded; B's initial status is just whatever put left.
        assert self._status_value(store, finding_a) == "tracing"

    def test_propagation_is_idempotent(self, store) -> None:
        """Re-affirming the same retraction doesn't double-stamp
        the caveats list."""
        finding_id, primary_id = self._seed_established_finding_with_chain(store)
        n1 = store.set_retraction_status(primary_id, status="retracted", reason="r1")
        n2 = store.set_retraction_status(primary_id, status="retracted", reason="r2")
        # Second call sees the existing caveat and skips.
        assert n1 == 1
        assert n2 == 0
        ref = store.get_ref(kind="finding", id=finding_id)
        caveats = (ref.meta or {}).get("retraction_caveats") or []
        assert len(caveats) == 1

    def test_clean_status_no_propagation(self, store) -> None:
        """``status=None`` (a clean re-check) only touches
        ``retraction_checked_at`` — no finding regrades."""
        finding_id, primary_id = self._seed_established_finding_with_chain(store)
        n = store.set_retraction_status(primary_id, status=None)
        assert n == 0
        assert self._status_value(store, finding_id) == "established"

    def test_opt_out_via_propagate_false(self, store) -> None:
        """Bulk backfills can disable cascade with
        ``propagate_to_findings=False``."""
        finding_id, primary_id = self._seed_established_finding_with_chain(store)
        n = store.set_retraction_status(
            primary_id,
            status="retracted",
            reason="r",
            propagate_to_findings=False,
        )
        assert n == 0
        assert self._status_value(store, finding_id) == "established"


# ── refuted lifecycle (docs/backlog/quest-dossier-dialectic.md
#    §"Refuted lifecycle") — terminal STATUS:refuted applied via the
#    existing tag verb, with an outbound retracted-by link to the ruling ──


class TestRefutedLifecycle:
    """A rejected hypothesis finding: mint the negative ruling as an
    established finding, link the hypothesis to it with ``retracted-by``, tag
    the hypothesis ``STATUS:refuted``. No new transition machinery —
    the tag verb + the generic ``link(rel=...)`` door (already exercised
    for Taproot relations in ``TestLinkTaprootRouting``) are enough."""

    def _mint_finding(self, store, *, title: str, cite_key: str) -> int:
        _seed_paper(store, cite_key=cite_key)
        h = _make_handler(store)
        resp = h.put(title=title, body=f"{title} body text", cited_in=cite_key)
        return int(_search(r"id=(\d+)", resp.body).group(1))

    def test_tag_refuted_stamps_status(self, store) -> None:
        """``tag(..., tags=['STATUS:refuted'])`` stamps the closed-vocab
        value; ``get`` reflects it."""
        hyp_id = self._mint_finding(
            store, title="d-gate hypothesis", cite_key="paper-hyp"
        )
        h = _make_handler(store)
        h.tag(id=hyp_id, add=["STATUS:refuted"])
        out = h.get(id=hyp_id)
        assert "STATUS:refuted" in out.body

    def test_retracted_by_link_round_trips_to_ruling(self, store: Any) -> None:
        """Both relation queries find the stored hypothesis-to-ruling edge."""
        hyp_id = self._mint_finding(
            store, title="d-gate hypothesis", cite_key="paper-hyp2"
        )
        ruling_id = self._mint_finding(
            store, title="d-gate does not gate barrier", cite_key="paper-ruling"
        )
        h = _make_handler(store)
        # established is worker-owned (handler tag refuses it): set via store.
        from precis.store.types import Tag

        store.add_tag(
            ruling_id,
            Tag.closed("STATUS", "established"),
            set_by="system",
            replace_prefix=True,
        )
        h.link(id=hyp_id, target=f"fi{ruling_id}", rel="retracted-by")
        h.tag(id=hyp_id, add=["STATUS:refuted"])

        forward = store.links_for(hyp_id, direction="out", relation="retracted-by")
        assert [(link.relation, link.dst_ref_id) for link in forward] == [
            ("retracted-by", ruling_id)
        ]
        inverse = store.links_for(ruling_id, direction="out", relation="retracts")
        assert inverse == forward

        # The hypothesis itself is now refuted and excluded from default
        # search — the do-not-repropose ledger. (The "no finding matches"
        # miss message legitimately echoes the query text back, so assert
        # on the hypothesis's own id, not a substring of the query.)
        out_default = h.search(q="d-gate hypothesis")
        assert str(hyp_id) not in out_default.body
        out_explicit = h.search(q="d-gate hypothesis", status="refuted")
        assert str(hyp_id) in out_explicit.body


# ── delete backref guard (gr265228 ask 1) ────────────────────────────
#
# Soft-deleting a finding hub while a live chunk still carries a bare
# ``[fi<id>]`` cite strands a citation that keeps rendering as grounded
# after its target is gone. The guard lives in ``store.retire_ref``
# itself — the one seam both ``FindingHandler.delete`` (via the base
# ``NumericRefHandler._delete``) and ``taproot.hub``'s merge-loser
# retire share — so this exercises it through the handler's ``delete``
# verb, the only door findings normally use.


class TestDeleteBackrefGuard:
    def _mint_finding(self, store, *, title: str, cite_key: str) -> int:
        _seed_paper(store, cite_key=cite_key)
        h = _make_handler(store)
        resp = h.put(title=title, body=f"{title} body text", cited_in=cite_key)
        return int(_search(r"id=(\d+)", resp.body).group(1))

    def _seed_citer(self, store, *, text: str, kind: str = "draft") -> int:
        """A live chunk carrying ``text``. The backref query is scoped to
        ``draft`` documents (gr477211): only prose being written and
        exported treats ``[fi<id>]`` as a grounding cite; the same token
        in a conv or memory is a quote of one."""
        import uuid

        from precis.store.types import ChunkInsert

        slug = None if kind == "memory" else f"citer-{uuid.uuid4().hex[:8]}"
        ref = store.insert_ref(kind=kind, slug=slug, title=text[:80], meta={})
        store.chunks.insert_chunks(ref.id, [ChunkInsert(ord=0, text=text, meta={})])
        return ref.id

    def test_delete_refuses_when_live_chunk_cites_it(self, store) -> None:
        fid = self._mint_finding(store, title="cited claim", cite_key="paper-del1")
        citer_id = self._seed_citer(store, text=f"As shown, X holds [fi{fid}].")
        h = _make_handler(store)

        with pytest.raises(BadInput) as exc:
            h.delete(id=fid)
        msg = str(exc.value)
        assert f"fi{fid}" in msg
        assert "1 live chunk" in msg
        assert f"dr{citer_id}" in msg
        assert exc.value.next  # names the fix-cites-first recovery path

        # The finding is untouched — still live.
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT retired_at FROM refs WHERE ref_id = %s", (fid,)
            ).fetchone()
        assert row is not None and row[0] is None

    def test_delete_ignores_quotes_in_non_draft_documents(self, store) -> None:
        """A conv or memory quoting ``[fi<id>]`` is a record of a cite, not
        a grounding cite — it must not block the retire (gr477211: the
        fi449493 merge was held by a done gripe's quoted sentence)."""
        fid = self._mint_finding(store, title="quoted claim", cite_key="paper-del5")
        self._seed_citer(
            store, text=f"The draft said '... holds [fi{fid}]'.", kind="conv"
        )
        self._seed_citer(store, text=f"Minted [fi{fid}] today.", kind="memory")
        h = _make_handler(store)

        resp = h.delete(id=fid)
        assert f"id={fid}" in resp.body

    def test_delete_succeeds_when_uncited(self, store) -> None:
        """An uncited finding deletes exactly as before — unchanged
        behaviour, the guard only fires when there's something to strand."""
        fid = self._mint_finding(store, title="uncited claim", cite_key="paper-del2")
        h = _make_handler(store)

        resp = h.delete(id=fid)
        assert f"id={fid}" in resp.body

        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT retired_at FROM refs WHERE ref_id = %s", (fid,)
            ).fetchone()
        assert row is not None and row[0] is not None

    def test_delete_ignores_pinned_and_other_id_cites(self, store) -> None:
        """The guard's regex is the exact bare ``[fi<id>]`` bracket (same
        scope as the draft-lint's dangling-handle check) — a pinned form
        or a cite naming a *different* finding id doesn't block."""
        fid = self._mint_finding(store, title="claim A", cite_key="paper-del3")
        other_fid = self._mint_finding(store, title="claim B", cite_key="paper-del4")
        self._seed_citer(
            store,
            text=f"Pinned [fi{fid}>pc1] and a different finding [fi{other_fid}].",
        )
        h = _make_handler(store)

        resp = h.delete(id=fid)
        assert f"id={fid}" in resp.body


class TestDefaultCohortRankFusion:
    """gr458942 regression: the default (no ``status=``) cohort must rank
    established rows and claim hubs by relevance together. Two separately
    capped bucket queries appended established-first let ten weak
    established matches fill the page and trim off a hub that matched the
    query best — on prod every ammonia Faradaic-efficiency query returned
    uranium-adsorbent findings."""

    _TOPICS = (
        "zeolite pellets",
        "membrane thickness",
        "flow-cell gaskets",
        "reference electrodes",
        "gas diffusion layers",
        "ionomer loading",
        "stirring rate",
        "electrolyte purity",
        "cell temperature",
        "sampling interval",
    )

    def test_hub_outranks_a_saturated_established_bucket(self, store) -> None:
        from precis.store.types import Tag

        _seed_paper(store, cite_key="decoy-src")
        h = _make_handler(store)
        for n, topic in enumerate(self._TOPICS):
            resp = h.put(
                title=f"decoy {n} on {topic} mentions ammonia Faradaic efficiency once",
                body=(
                    f"Decoy {n} about {topic} notes ammonia Faradaic efficiency in "
                    "passing, then moves on to unrelated assembly details."
                ),
                cited_in="decoy-src",
            )
            rid = int(_search(r"id=(\d+)", resp.body).group(1))
            store.add_tag(
                rid,
                Tag.closed("STATUS", "established"),
                set_by="chase",
                replace_prefix=True,
            )
        hub_id = mint_hub(
            store,
            CanonicalClaim(
                sentence=(
                    "Ammonia Faradaic efficiency: the Ru-Cu alloy holds ammonia "
                    "Faradaic efficiency above 92 percent, an ammonia Faradaic "
                    "efficiency record for nitrate reduction."
                ),
                scope={"catalyst": "Ru-Cu"},
            ),
        )

        out = h.search(q="ammonia Faradaic efficiency", page_size=10)

        assert str(hub_id) in out.body
        # The page stays full of cohort rows — the over-fetch filter must not
        # shrink a page that had ten qualifying matches available.
        assert out.body.count("decoy ") >= 9


# ── error contract (gr494831 M3: a refusal names the fix) ────────────


def test_refine_now_rejects_other_values_with_next(store) -> None:
    h = _make_handler(store)
    with pytest.raises(BadInput, match="refine= accepts only 'now'") as ei:
        h.edit(id=1, refine="later")
    assert 'create {"path": "finding/edit", "id": "fi<N>", "refine": "now"}' in str(
        ei.value.next
    )


def test_edit_unknown_finding_names_the_search(store) -> None:
    h = _make_handler(store)
    with pytest.raises(BadInput, match="no finding with ref_id=999999") as ei:
        h.edit(id=999999, unacquirable_note="print-only")
    assert 'search {"t": "finding"' in str(ei.value.next)


# ── edit(mode='find-replace'|'replace') — the body edit (gr509620) ────


class TestEditBody:
    """``edit(kind='finding', id=N, mode=…, find=…, text=…)`` rewrites a
    plain finding's ``finding_body`` chunk — delete+insert, old text in a
    ``body_replaced`` ref_event, and the recorded chunk citations
    re-validated in the same transaction."""

    def _put_finding(
        self,
        store,
        *,
        body: str = "Claim prose with an overreaching clause to strike.",
        cited_in: str = "miller23a~0",
    ) -> int:
        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(title="the claim", body=body, scope={}, cited_in=cited_in)
        return int(_search(r"id=(\d+)", resp.body).group(1))

    def _body(self, store, ref_id: int) -> str | None:
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT text FROM chunks WHERE ref_id = %s "
                "AND chunk_kind = 'finding_body' AND retired_at IS NULL "
                "ORDER BY ord LIMIT 1",
                (ref_id,),
            ).fetchone()
        return row[0] if row else None

    def test_find_replace_edits_the_span(self, store) -> None:
        fid = self._put_finding(store)
        h = _make_handler(store)
        out = h.edit(
            id=fid,
            mode="find-replace",
            find="an overreaching clause",
            text="a hedged clause",
        )
        assert "edited body of" in out.body
        assert self._body(store, fid) == "Claim prose with a hedged clause to strike."

    def test_find_replace_delete_span(self, store) -> None:
        fid = self._put_finding(store)
        h = _make_handler(store)
        h.edit(id=fid, find=" with an overreaching clause", text="")
        assert self._body(store, fid) == "Claim prose to strike."

    def test_replace_rewrites_whole_body(self, store) -> None:
        fid = self._put_finding(store)
        h = _make_handler(store)
        out = h.edit(id=fid, mode="replace", text="Entirely new claim prose.")
        assert "replaced body of" in out.body
        assert self._body(store, fid) == "Entirely new claim prose."

    def test_missing_find_refused_with_next(self, store) -> None:
        fid = self._put_finding(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="not found") as ei:
            h.edit(id=fid, find="no such span", text="x")
        assert ei.value.next
        assert self._body(store, fid) == (
            "Claim prose with an overreaching clause to strike."
        )

    def test_text_alone_without_find_points_at_replace(self, store) -> None:
        fid = self._put_finding(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="requires find=") as ei:
            h.edit(id=fid, text="new body")
        assert "mode='replace'" in str(ei.value.next)

    def test_replace_refuses_stray_anchors(self, store) -> None:
        fid = self._put_finding(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="takes text= only"):
            h.edit(id=fid, mode="replace", text="x", find="y")

    def test_citation_still_resolves_after_edit(self, store) -> None:
        fid = self._put_finding(store)
        h = _make_handler(store)
        out = h.edit(id=fid, find="overreaching", text="narrower")
        assert "citation re-validated" in out.body
        # The derived-from edge to the cited chunk is untouched.
        links = store.links_for(fid, direction="out", relation="derived-from")
        assert len(links) == 1
        assert links[0].dst_ord == 0
        with store.pool.connection() as conn:
            alive = conn.execute(
                "SELECT 1 FROM chunks WHERE chunk_id = %s AND retired_at IS NULL",
                (links[0].dst_chunk_id,),
            ).fetchone()
        assert alive is not None

    def test_dangling_chunk_citation_refuses_the_edit(self, store) -> None:
        fid = self._put_finding(store)
        # Delete the chunk the finding cites (re-ingest does exactly this):
        # the derived-from edge cascades away and meta.chain[0].ord dangles.
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM chunks WHERE ref_id = ("
                "  SELECT dst_ref_id FROM links WHERE src_ref_id = %s "
                "  AND relation = 'derived-from')",
                (fid,),
            )
        h = _make_handler(store)
        with pytest.raises(BadInput, match="no longer resolves"):
            h.edit(id=fid, find="overreaching", text="narrower")
        # Rolled back whole — the body is unchanged.
        assert self._body(store, fid) == (
            "Claim prose with an overreaching clause to strike."
        )

    def test_body_replaced_event_written_with_reason(self, store) -> None:
        fid = self._put_finding(store)
        h = _make_handler(store)
        h.edit(
            id=fid,
            find="an overreaching clause",
            text="a hedged clause",
            reason="clause overstated the scope",
        )
        events = store.events_for(fid, event="body_replaced")
        assert len(events) == 1
        payload = events[0].payload
        assert payload["old_text"] == (
            "Claim prose with an overreaching clause to strike."
        )
        assert payload["new_text"] == "Claim prose with a hedged clause to strike."
        assert payload["reason"] == "clause overstated the scope"

    def test_reason_rejected_on_other_ops_but_allowed_here(self, store) -> None:
        fid = self._put_finding(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="reason= applies"):
            h.edit(id=fid, unacquirable_note="print-only", reason="why")

    def test_hub_body_edit_refused(self, store) -> None:
        hub_id = mint_hub(
            store,
            CanonicalClaim(sentence="A claim sentence.", scope={}),
        )
        h = _make_handler(store)
        with pytest.raises(BadInput, match="TAPROOT:claim hub") as ei:
            h.edit(id=hub_id, find="claim", text="other")
        assert '"title":' in str(ei.value.next)

    def test_edit_by_fi_handle_and_pub_id(self, store) -> None:
        fid = self._put_finding(store)
        h = _make_handler(store)
        out = h.edit(id=f"fi{fid}", find="overreaching", text="narrower")
        assert "edited body" in out.body
        with store.pool.connection() as conn:
            pub_id = conn.execute(
                "SELECT id_value FROM ref_identifiers "
                "WHERE ref_id = %s AND id_kind = 'pub_id'",
                (fid,),
            ).fetchone()[0]
        out = h.edit(id=pub_id, find="narrower", text="still narrower")
        assert "edited body" in out.body
        assert self._body(store, fid) == (
            "Claim prose with an still narrower clause to strike."
        )

    def test_body_edit_exclusive_with_pick_candidate(self, store) -> None:
        fid = self._put_finding(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="exactly one"):
            h.edit(id=fid, find="overreaching", text="x", pick_candidate="a")

    def test_dry_run_previews_without_writing(self, store) -> None:
        fid = self._put_finding(store)
        h = _make_handler(store)
        out = h.edit(id=fid, find="overreaching", text="narrower", dry_run=True)
        assert "narrower" in out.body  # the diff shows the replacement line
        assert self._body(store, fid) == (
            "Claim prose with an overreaching clause to strike."
        )

    def test_unknown_mode_refused(self, store) -> None:
        fid = self._put_finding(store)
        h = _make_handler(store)
        with pytest.raises(BadInput, match="mode="):
            h.edit(id=fid, mode="append", text="x")

    def test_empty_result_refused(self, store) -> None:
        fid = self._put_finding(store, body="only this")
        h = _make_handler(store)
        with pytest.raises(BadInput, match="empty body"):
            h.edit(id=fid, find="only this", text="")

    def test_chunk_pinned_edge_rehomes(self, store) -> None:
        """A link pinned at the body chunk re-homes onto the
        replacement chunk across the delete+insert — the edge survives
        and the ack names the re-point (gr782951, review td784428)."""
        fid = self._put_finding(store)
        other = _seed_paper(store, cite_key="other17")
        with store.pool.connection() as conn:
            chunk_id = conn.execute(
                "SELECT chunk_id FROM chunks WHERE ref_id = %s "
                "AND chunk_kind = 'finding_body'",
                (fid,),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO links (src_ref_id, dst_ref_id, dst_chunk_id, "
                "relation, set_by) VALUES (%s, %s, %s, 'related-to', 'agent')",
                (other, fid, chunk_id),
            )
        h = _make_handler(store)
        out = h.edit(id=fid, find="overreaching", text="narrower")
        assert "re-pointed 1 edge(s)" in out.body
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT dst_chunk_id FROM links WHERE src_ref_id = %s "
                "AND dst_ref_id = %s AND relation = 'related-to'",
                (other, fid),
            ).fetchone()
            new_chunk = conn.execute(
                "SELECT chunk_id FROM chunks WHERE ref_id = %s "
                "AND chunk_kind = 'finding_body'",
                (fid,),
            ).fetchone()[0]
        assert row is not None, "chunk-pinned edge was dropped by the rewrite"
        assert int(row[0]) == int(new_chunk)

    def test_chunk_pinned_edge_previewed_on_dry_run(self, store) -> None:
        """The body edit's dry-run names the re-home a bare diff hides
        (gr782951, review td784428)."""
        fid = self._put_finding(store)
        other = _seed_paper(store, cite_key="other17")
        with store.pool.connection() as conn:
            chunk_id = conn.execute(
                "SELECT chunk_id FROM chunks WHERE ref_id = %s "
                "AND chunk_kind = 'finding_body'",
                (fid,),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO links (src_ref_id, dst_ref_id, dst_chunk_id, "
                "relation, set_by) VALUES (%s, %s, %s, 'related-to', 'agent')",
                (other, fid, chunk_id),
            )
        h = _make_handler(store)
        out = h.edit(id=fid, find="overreaching", text="narrower", dry_run=True)
        assert "chunk-pinned edges:" in out.body
        assert "1 would re-point onto the rewritten chunk" in out.body
        assert self._body(store, fid) == (
            "Claim prose with an overreaching clause to strike."
        )


# ── search view='count' (gr518170) ───────────────────────────────────


class TestCountView:
    """``search(view='count')`` — the filtered finding total plus the
    live claim-graph census: hubs by publish state and trust tier,
    edges by relation."""

    def _graph(self, store) -> None:
        """One tracing finding, two unminted hubs, and one edge of each
        census bucket — establishes + contradicts (evidence), refines
        (claim), derived-from (lineage)."""
        from precis.taproot.hub import attach_evidence, link_claims

        _seed_paper(store)
        h = _make_handler(store)
        resp = h.put(
            title="the claim", body="claim body", scope={}, cited_in="miller23a~0"
        )
        hub1 = mint_hub(
            store, CanonicalClaim(sentence="Hub one claim sentence.", scope={})
        )
        hub2 = mint_hub(
            store,
            CanonicalClaim(sentence="Hub two, a different claim.", scope={}),
        )
        paper = _seed_paper(store, cite_key="ev23a")
        attach_evidence(
            store,
            hub_ref_id=hub1,
            paper_ref_id=paper,
            role="establishes",
            meta={"support": "yes", "verified_by": "test"},
            set_by="system",
        )
        attach_evidence(
            store,
            hub_ref_id=hub2,
            paper_ref_id=paper,
            role="contradicts",
            meta={"support": "no", "verified_by": "test"},
            set_by="system",
        )
        link_claims(
            store,
            from_hub_ref_id=hub2,
            to_hub_ref_id=hub1,
            relation="refines",
            set_by="system",
        )
        store.add_link(
            src_ref_id=hub1,
            dst_ref_id=paper,
            relation="derived-from",
            set_by="system",
        )

    def test_count_view_reports_total_and_census(self, store) -> None:
        self._graph(store)
        out = _make_handler(store).search(view="count")
        assert "# 3 finding entries" in out.body
        assert "claim hubs: 2 live" in out.body
        assert "unminted 2" in out.body
        assert "verified 1" in out.body
        assert "disputed 1" in out.body
        assert "edges on live hubs: 4" in out.body
        assert "establishes 1" in out.body
        assert "contradicts 1" in out.body
        assert "refines 1" in out.body
        assert "derived-from 1" in out.body
        assert out.result_count == 3

    def test_count_view_status_narrows_head_not_census(self, store) -> None:
        """``status=`` desugars on the ref total; the hub census is
        corpus-level by design (a hub census filtered by a finding query
        would mislabel)."""
        self._graph(store)
        out = _make_handler(store).search(view="count", status="tracing")
        assert "# 1 finding entry" in out.body
        assert "claim hubs: 2 live" in out.body

    def test_count_view_group_by_state(self, store) -> None:
        self._graph(store)
        out = _make_handler(store).search(view="count", group_by="state")
        assert "state:" in out.body
        assert "  STATUS:tracing: 1" in out.body
        assert "  STATUS:canonical: 2" in out.body

    def test_count_view_refuses_trust(self, store) -> None:
        with pytest.raises(BadInput, match="trust="):
            _make_handler(store).search(view="count", trust="signed")

    def test_count_view_refuses_unknown_view(self, store) -> None:
        with pytest.raises(BadInput, match="unknown view"):
            _make_handler(store).search(view="bogus")

    def test_count_view_q_filters_on_body_chunks(self, store) -> None:
        """``q=`` on the count matches ``finding_body`` chunks
        (``q_in_chunks=True`` — the hybrid legs rank over chunk text,
        so the count must filter it), not just titles."""
        self._graph(store)
        out = _make_handler(store).search(view="count", q="claim body")
        assert "# 1 finding entry" in out.body


@pytest.mark.parametrize("status", [None, "established"])
def test_search_view_index_lists_one_line_per_hit(
    store: Any, status: str | None
) -> None:
    seed = TestSearch()
    first = seed._seed_finding(
        store,
        cite_key="index-a",
        title="first claim",
        body="first body",
        status="established",
    )
    second = seed._seed_finding(
        store,
        cite_key="index-b",
        title="second claim",
        body="second body",
        status="established",
    )
    h = _make_handler(store)
    default = h.search(status=status).body
    out = h.search(status=status, view="index")
    assert out.body.splitlines() == [
        f"- second claim (fi{second}) — established",
        f"- first claim (fi{first}) — established",
    ]
    assert default.index("second claim") < default.index("first claim")
