"""Short-code collision precedence — one winner on every path (gr693825).

A legacy opaque mint can collide with the decimal handle grammar
(``Pc1234`` ≈ ``pc<chunk_id>``, ``Me1234`` ≈ ``me<ref_id>``,
``dc1234`` ≈ ``dc<chunk_id>`` — ``handle_registry.parse`` folds the
code's case). The documented precedence graph resolution
(``draft_markup._resolve_reference``) and the ``migrate-refs`` prose
migration already use gives universal resolutions priority over opaque
``chunks.handle`` mints. Clicks, hovers and forks use
``DraftStore.resolve_chunk_token``. Badges batch the same ownership
checks. The collision cases cover all four surfaces:

* ``/c/<token>`` (``goto_chunk`` — the click),
* ``/preview/chunk/<token>`` (``preview_chunk`` — the hover),
* ``fork_draft``'s in-prose ``¶``-xref remap, and
* ``DraftStore.anchored_todos`` (the SmartDraft request badges).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from precis.runtime import PrecisRuntime
from precis.store.store import Store
from precis_web.app import create_app
from precis_web.config import WebConfig

#: Live universal owners win the first four cases. The final case falls
#: back to a legacy mint on a paper chunk when the universal lookup misses.
_CASES = ("paper-chunk", "padded-paper-chunk", "memory", "draft-chunk", "paper-mint")
_PAPER_CASES = ("paper-chunk", "padded-paper-chunk", "paper-mint")


def _project(store: Store, title: str) -> int:
    return store.insert_ref(kind="todo", slug=None, title=title).id


def _draft(store: Store, name: str) -> tuple[int, int]:
    proj = _project(store, f"proj {name}")
    ref, title = store.drafts.create_draft(
        name=name, title=f"T {name}", project_ref_id=proj
    )
    return ref.id, title.chunk_id


def _add_para(store: Store, ref_id: int, after: str, text: str) -> int:
    return store.drafts.add_chunks(
        ref_id=ref_id, chunk_kind="paragraph", text=text, at={"after": after}
    )[0].chunk_id


def _set_handle(store: Store, chunk_id: int, handle: str) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE chunks SET handle = %s WHERE chunk_id = %s",
            (handle, chunk_id),
        )


def _todo(store: Store, anchor: str) -> int:
    return store.insert_ref(
        kind="todo", slug=None, title=f"req {anchor}", meta={"anchor": anchor}
    ).id


@pytest.mark.parametrize("case", _CASES)
def test_short_code_collision_picks_the_same_winner_on_all_four_paths(
    store: Store, runtime_with_store: PrecisRuntime, tmp_path: Path, case: str
) -> None:
    # Set up the winning chunk or record and its canonical address.
    if case in _PAPER_CASES:
        paper_id = store.insert_ref(
            kind="paper", slug="winner-pc", title="Winning Paper"
        ).id
        with store.pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO chunks (ref_id, set_by, ord, chunk_kind, text) "
                "VALUES (%s, 'agent', 3, 'paragraph', %s) RETURNING chunk_id",
                (paper_id, "winning paper passage about precedence"),
            ).fetchone()
            assert row is not None
            n = int(row[0])
        token, canon = f"Pc{n}", f"pc{n}"
        if case == "padded-paper-chunk":
            token = f"Pc00{n}"
        if case == "paper-mint":
            # A todo occupies this ref ID, so the memory address misses.
            token = f"Me{_project(store, 'Non-memory decimal owner')}"
            _set_handle(store, n, token)
            assert store.drafts.get_draft_chunk(token) is None
    elif case == "memory":
        n = store.insert_ref(
            kind="memory", slug=None, title="winning memory on precedence"
        ).id
        token, canon = f"Me{n}", f"me{n}"
    else:
        b_ref_id, b_title = _draft(store, "prec-b")
        n = _add_para(store, b_ref_id, f"dc{b_title}", "winning draft paragraph for dc")
        # Mixed case on the mint: ``Dc1234`` is a stored spelling the
        # decimal grammar claims (parse folds the code's case), so the
        # badge must land under the live ``dc1234`` winner.
        token, canon = f"Dc{n}", f"dc{n}"

    # Draft A holds a `¶` cross-ref and a change-request todo uses the
    # same token. The live universal cases also have a competing mint.
    a_ref_id, a_title = _draft(store, f"prec-a-{case}")
    z = _add_para(store, a_ref_id, f"dc{a_title}", "minted loser paragraph")
    if case != "paper-mint":
        _set_handle(store, z, token)
    referrer = _add_para(store, a_ref_id, f"dc{z}", f"see [¶{token}]")
    todo = _todo(store, token)

    client = TestClient(
        create_app(
            runtime=runtime_with_store,
            web_config=WebConfig(auth_required=False, corpus_dir=tmp_path),
        )
    )

    # Path 1 — the click: /c/<token> must land on the live winner.
    click = client.get(f"/c/{token}", follow_redirects=False)
    assert click.status_code == 303
    location = click.headers["location"]
    if case in _PAPER_CASES:
        assert location == f"/r/paper/{paper_id}?chunk=3"
    elif case == "memory":
        assert location == f"/r/memory/{n}"
    else:
        assert location.startswith("/smartdraft/")
        assert f"focus=dc{n}" in location
        assert f"focus=dc{z}" not in location

    # Path 2 — the hover: /preview/chunk/<token> quotes the live winner,
    # never the mint owner.
    hover = client.get(f"/preview/chunk/{token}")
    assert hover.status_code == 200
    assert "minted loser paragraph" not in hover.text
    if case in _PAPER_CASES:
        assert "winning paper passage about precedence" in hover.text
        assert "Winning Paper" in hover.text
    elif case == "memory":
        assert "winning memory on precedence" in hover.text
    else:
        assert "winning draft paragraph for dc" in hover.text

    # Path 3 — the fork remap: [¶<token>] normalises to the live winner's
    # canonical handle, never the copy of the mint owner.
    new_ref = store.drafts.fork_draft(
        a_ref_id, _project(store, f"prec-dst-{case}"), new_slug=f"prec-dst-{case}"
    )
    src_order = store.drafts.reading_order(a_ref_id)
    dst_order = store.drafts.reading_order(new_ref.id)
    ri = next(i for i, s in enumerate(src_order) if s.chunk_id == referrer)
    assert dst_order[ri].text == f"see [{canon}]"

    # Path 4 — the request badges group the token under the winner's
    # canonical chunk handle.
    assert todo not in {
        row["ref_id"]
        for row in store.drafts.anchored_todos([f"dc{z}"]).get(f"dc{z}", [])
    }
    if case != "memory":
        assert todo in {
            row["ref_id"] for row in store.drafts.anchored_todos([canon]).get(canon, [])
        }


def test_badges_keep_unclaimed_decimal_shaped_mints_case_exact(store: Store) -> None:
    ref_id, title = _draft(store, "case-exact-badges")
    other = _add_para(store, ref_id, f"dc{title}", "Second mint")
    # This ID belongs to a todo, so neither spelling resolves to a memory.
    n = _project(store, "Non-memory at the decimal address")
    upper, lower = f"Me{n}", f"me{n}"
    _set_handle(store, title, upper)
    _set_handle(store, other, lower)
    upper_todo = _todo(store, upper)
    lower_todo = _todo(store, f"¶{lower}")

    for token, expected in ((upper, upper_todo), (lower, lower_todo)):
        badges = store.drafts.anchored_todos([token])
        assert [row["ref_id"] for row in badges[token]] == [expected]


def test_fork_resolves_mint_before_copy_claims_its_decimal_address(
    store: Store,
) -> None:
    ref_id, title = _draft(store, "fork-mint-source")
    _, mint_owner = _draft(store, "external-mint")
    referrer = _add_para(store, ref_id, f"dc{title}", "Source paragraph")
    project = _project(store, "fork-mint-target")
    with store.pool.connection() as conn:
        # Reserve a sequence value so we know the ID the first copy will take.
        row = conn.execute(
            "SELECT nextval(pg_get_serial_sequence('chunks', 'chunk_id'))"
        ).fetchone()
        assert row is not None
        first_copy_id = int(row[0]) + 1
    token = f"Dc{first_copy_id}"
    _set_handle(store, mint_owner, token)
    store.drafts.edit_text(f"dc{referrer}", f"See [¶{token}].")

    fork = store.drafts.fork_draft(ref_id, project, new_slug="fork-mint-target")
    copied_title, copied_paragraph = store.drafts.reading_order(fork.id)
    assert copied_title.chunk_id == first_copy_id
    assert copied_paragraph.text == f"See [dc{mint_owner}]."


class _CountingConn:
    """Delegates to a real connection, counting ``execute`` calls."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self.executed = 0

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        self.executed += 1
        return self._conn.execute(*args, **kwargs)


def test_badge_anchor_lookup_cost_does_not_grow_with_handles(store: Store) -> None:
    """gr825757: one ownership query plus one legacy-anchor query per call."""
    ref_id, title = _draft(store, "badge-batching")
    handles = [f"dc{title}"]
    mints: dict[str, int] = {}
    for i in range(6):
        cid = _add_para(store, ref_id, handles[-1], f"para {i}")
        token = f"Me{_project(store, f'Non-memory owner {i}')}"
        _set_handle(store, cid, token)
        mints[token] = _todo(store, f"¶{token}")
        handles.append(f"dc{cid}")

    def check_groups(expected: dict[str, int]) -> None:
        with store.pool.connection() as conn:
            counting: Any = _CountingConn(conn)
            groups, _ = store.drafts._todo_anchor_groups(list(expected), conn=counting)
            assert all(groups[h] == h for h in expected)
            assert counting.executed == 2
        badges = store.drafts.anchored_todos(list(expected))
        assert {h: [row["ref_id"] for row in rows] for h, rows in badges.items()} == {
            h: [todo] for h, todo in expected.items()
        }

    by_address = dict(zip(handles[1:], mints.values(), strict=True))
    check_groups(dict(list(by_address.items())[:1]))
    check_groups(by_address)
    check_groups(mints)
    # Case folding applies to decimal addresses, but none of these mints
    # has a decimal owner. The unminted spellings have no badges.
    assert store.drafts.anchored_todos([token.lower() for token in mints]) == {}


@pytest.mark.parametrize(
    "redirect", ["record", "chunk", "record-to-chunk", "converted"]
)
def test_badge_lookup_respects_decimal_redirects(store: Store, redirect: str) -> None:
    ref_id, title = _draft(store, f"redirect-{redirect}")
    cid = _add_para(store, ref_id, f"dc{title}", "Legacy mint holder")
    if redirect in ("chunk", "record-to-chunk"):
        paper = store.insert_ref(kind="paper", slug="redirect-paper", title="Paper")
        with store.pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO chunks (ref_id, set_by, ord, chunk_kind, text) "
                "VALUES (%s, 'agent', 3, 'paragraph', 'survivor') RETURNING chunk_id",
                (paper.id,),
            ).fetchone()
            assert row is not None
            conn.execute(
                "INSERT INTO chunk_supersede "
                "(old_chunk_id, new_chunk_id, src_ref_id, dst_ref_id) VALUES (%s, %s, %s, %s)",
                (cid, row[0], ref_id, paper.id),
            )
        # The old chunk ID is now addressed through the supersede map.
        token = f"Pc{cid}"
        if redirect == "record-to-chunk":
            original = store.insert_ref(
                kind="memory",
                slug=None,
                title="Old memory",
                meta={"superseded_by": token},
            )
            store.retire_ref(original.id)
            token = f"Me{original.id}"
    elif redirect == "record":
        survivor = store.insert_ref(kind="memory", slug=None, title="Surviving memory")
        middle = store.insert_ref(
            kind="memory",
            slug=None,
            title="Middle memory",
            meta={"superseded_by": survivor.id},
        )
        original = store.insert_ref(
            kind="memory",
            slug=None,
            title="Old memory",
            meta={"superseded_by": f"me{middle.id}"},
        )
        store.retire_ref(middle.id)
        store.retire_ref(original.id)
        token = f"Me{original.id}"
    else:
        converted = store.insert_ref(
            kind="datasheet",
            slug="converted-badge-owner",
            title="Converted paper",
            meta={"converted_from_kind": "paper"},
        )
        token = f"Pa{converted.id}"
    _set_handle(store, cid, token)
    todo = _todo(store, f"¶{token}")
    assert store.drafts.resolve_chunk_token(token) is not None
    with store.pool.connection() as conn:
        counting: Any = _CountingConn(conn)
        exact, decimal = store.drafts._todo_anchor_groups(
            [f"dc{cid}", token], conn=counting
        )
        assert counting.executed == 2
        assert exact[token] == token
        assert decimal[token.lower()] == token
    badges = store.drafts.anchored_todos([f"dc{cid}"])
    assert badges == {}
    badges = store.drafts.anchored_todos([token])
    assert [row["ref_id"] for row in badges[token]] == [todo]
