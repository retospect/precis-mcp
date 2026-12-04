"""gr650381: the chase re-grounds a finding's paper-level ``derived-from``
edge at the passage it verified by adding a chunk-level edge beside it,
and migration 0386 backfills the findings verified before it did. Both are
insert-only: the paper-level edge is kept.

Findings minted through the MCP verbs carry trust-stamped (version 1)
links, so both stamped and unstamped seeds are covered, the stamped ones
inside :func:`revision_context`."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import nullcontext
from typing import Any
from unittest.mock import patch

import psycopg
import pytest
from psycopg.rows import dict_row

from precis.store import Store
from precis.store.revision_context import revision_context
from precis.workers.chase import FindingRow, advance_finding
from tests.conftest import MIGRATIONS_DIR, _active_dsn
from tests.test_taproot_chase_bridge import _seed_finding, _seed_paper

_VERIFY_PATH = "precis.workers.chase._verify_support_with_caveats"
_NEXT_PATH = "precis.workers.chase._pick_next_hop"
_STUB_PATH = "precis.workers.chase._resolve_or_create_stub"
_BLOCK = "A direct measurement statement with no citations at all."


def _verdict(supports: str, *, terminal: bool) -> dict[str, Any]:
    return {
        "supports": supports,
        "terminal": terminal,
        "caveats": [],
        "cited_others": [],
        "same_setup": True,
    }


def _rows(store: Any, fid: int) -> list[dict[str, Any]]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT dst_ref_id, dst_chunk_id, meta ->> 'reason', trust_origin, "
            "trust_write_version FROM links "
            "WHERE src_ref_id = %s AND relation = 'derived-from' "
            "ORDER BY link_id",
            (fid,),
        ).fetchall()
    keys = ("ref", "chunk", "reason", "origin", "version")
    return [dict(zip(keys, r, strict=True)) for r in rows]


def _links(store: Any, fid: int) -> list[tuple[int | None, int]]:
    return [(r["chunk"], r["ref"]) for r in _rows(store, fid)]


def _chunk0(store: Any, ref_id: int) -> int:
    with store.pool.connection() as conn:
        return conn.execute(
            "SELECT chunk_id FROM chunks WHERE ref_id = %s AND ord = 0", (ref_id,)
        ).fetchone()[0]


def _paper_level_finding(
    store: Any, cite_key: str, *, stamped: bool
) -> tuple[int, FindingRow]:
    """A finding whose only edge is paper-level; ``stamped`` mints it as a
    converted writer, so its link is trust version 1."""
    pid = _seed_paper(store, cite_key=cite_key, blocks=[_BLOCK])
    ctx = revision_context(trust_origin="generated") if stamped else nullcontext()
    with ctx:
        finding = _seed_finding(store, cite_key=cite_key)
        # swap the helper's chunk-level edge for a paper-level one
        store.remove_link(
            src_ref_id=finding.ref_id,
            dst_ref_id=pid,
            dst_pos=0,
            relation="derived-from",
        )
        store.add_link(
            src_ref_id=finding.ref_id, dst_ref_id=pid, relation="derived-from"
        )
    assert _links(store, finding.ref_id) == [(None, pid)]
    assert _rows(store, finding.ref_id)[0]["version"] == int(stamped)
    return pid, finding


def _advance(store: Any, finding: FindingRow, verdict: dict[str, Any]) -> str:
    with patch(_VERIFY_PATH, return_value=verdict):
        with store.pool.connection() as conn:
            outcome, _ev = advance_finding(conn, store, finding, with_llm=True)
            conn.commit()
    return outcome


@pytest.mark.parametrize("stamped", [False, True])
def test_terminal_verification_regrounds_paper_level_link(
    store: Store, stamped: bool
) -> None:
    pid, finding = _paper_level_finding(store, "regr23a", stamped=stamped)

    assert _advance(store, finding, _verdict("yes", terminal=True)) == "terminated"

    rows = _rows(store, finding.ref_id)
    assert [(r["chunk"], r["ref"]) for r in rows] == [
        (None, pid),
        (_chunk0(store, pid), pid),
    ]
    assert rows[1]["origin"] == "generated"


@pytest.mark.parametrize("stamped", [False, True])
def test_regrounding_leaves_an_existing_chunk_level_row_alone(
    store: Store, stamped: bool
) -> None:
    pid = _seed_paper(store, cite_key="regr23b", blocks=[_BLOCK])
    ctx = revision_context(trust_origin="generated") if stamped else nullcontext()
    with ctx:
        finding = _seed_finding(store, cite_key="regr23b")  # chunk-level row
        store.add_link(
            src_ref_id=finding.ref_id,
            dst_ref_id=pid,
            relation="derived-from",
            meta={"reason": "the claim is read in this paper"},
        )
    before = _rows(store, finding.ref_id)
    assert len(before) == 2

    assert _advance(store, finding, _verdict("yes", terminal=True)) == "terminated"

    assert _rows(store, finding.ref_id) == before


@pytest.mark.parametrize(("supports", "grounds"), [("partial", True), ("no", False)])
def test_hop_grounds_only_at_a_supporting_passage(
    store: Store, supports: str, grounds: bool
) -> None:
    pid, finding = _paper_level_finding(store, "regr23c", stamped=True)
    nxt = _seed_paper(store, cite_key="regr23d")

    with patch(_NEXT_PATH, return_value=object()), patch(_STUB_PATH, return_value=nxt):
        outcome = _advance(store, finding, _verdict(supports, terminal=False))

    assert outcome == "advanced"
    grounded = [(_chunk0(store, pid), pid)] if grounds else []
    assert _links(store, finding.ref_id) == [(None, pid), *grounded, (None, nxt)]


@pytest.fixture
def raw(store: Store) -> Iterator[psycopg.Connection[dict[str, Any]]]:
    c = psycopg.connect(_active_dsn(), autocommit=True, row_factory=dict_row)
    try:
        yield c
    finally:
        c.close()


def _migrate(conn: psycopg.Connection[dict[str, Any]]) -> None:
    sql = (MIGRATIONS_DIR / "0386_finding_derived_from_regrounding.sql").read_text(
        encoding="utf-8"
    )
    conn.execute(sql)


def _record_verification(store: Any, finding: FindingRow, supports: str) -> None:
    pid = int(finding.meta["chain"][-1]["ref_id"])
    hop = {
        "ref_id": pid,
        "chunk_id": _chunk0(store, pid),
        "ord": 0,
        "verification": {"supports": supports},
    }
    with revision_context(trust_origin="generated"):
        store.update_ref(finding.ref_id, meta_patch={"chain": [hop]})


def test_migration_backfills_supporting_passages_only(
    store: Store, raw: psycopg.Connection[dict[str, Any]]
) -> None:
    yes_pid, yes = _paper_level_finding(store, "regr23e", stamped=True)
    _record_verification(store, yes, "yes")
    no_pid, no = _paper_level_finding(store, "regr23f", stamped=True)
    _record_verification(store, no, "no")
    dup_pid = _seed_paper(store, cite_key="regr23g", blocks=[_BLOCK])
    with revision_context(trust_origin="generated"):
        dup = _seed_finding(store, cite_key="regr23g")
        store.add_link(
            src_ref_id=dup.ref_id,
            dst_ref_id=dup_pid,
            relation="derived-from",
            meta={"reason": "the claim is read in this paper"},
        )
    _record_verification(store, dup, "partial")
    dup_before = _rows(store, dup.ref_id)

    _migrate(raw)
    first = [_rows(store, f.ref_id) for f in (yes, no, dup)]
    _migrate(raw)

    assert [_rows(store, f.ref_id) for f in (yes, no, dup)] == first
    assert _links(store, yes.ref_id) == [
        (None, yes_pid),
        (_chunk0(store, yes_pid), yes_pid),
    ]
    assert first[0][1]["origin"] == "generated"
    assert _links(store, no.ref_id) == [(None, no_pid)]
    # the chunk-level row was already there: nothing added, nothing changed
    assert first[2] == dup_before
