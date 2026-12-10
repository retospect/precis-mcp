"""Gripe triage on core content, slice 1: candidates, the claim and its release.

The old gripe tables are frozen once gripe moves to core, so a triage pass
must select, lease and read its batch from core and never touch the old
store doors or tables: each Store door fails the test, and the old content
tables are renamed away for the test's transaction. The verdict writes are not
on core yet, so the pass releases its leases and stands down before the model
call.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put

from precis.store import Store
from precis.testing import db
from precis.testing.content import (
    ACTOR,
    data_counts,
    derive_work_rows,
    register_type,
    registry_rows,
    seed_age,
    seed_expired_tagging,
)
from precis.todocore import check, gripe_claim, read
from precis.workers import gripe_triage as gt
from precis.workers import gripe_triage_check

#: The old content tables, renamed away for each test's transaction.
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")

pytestmark = pytest.mark.db


def _forbid_old(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "tx",
        "get_ref",
        "insert_ref",
        "stamp_ref_meta",
        "retire_ref",
        "add_tag",
        "remove_tag",
        "add_link",
        "tags_for",
    ):
        monkeypatch.setattr(
            store, name, Mock(side_effect=AssertionError(f"old store call {name}"))
        )
    monkeypatch.setattr(
        store,
        "chunks",
        SimpleNamespace(
            insert_chunks=Mock(side_effect=AssertionError("old chunks")),
            list_chunks_for_ref=Mock(side_effect=AssertionError("old chunks")),
        ),
    )


def _registry(connection: psycopg.Connection[Any]) -> None:
    types = registry_rows(connection)
    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
    ):
        if slug not in types:
            register_type(connection, type=slug, code=code)
    links = registry_rows(connection, links=True)
    for slug in ("related-to", "blocked-by", "supersedes"):
        if slug not in links:
            link_type_put(connection, slug=slug)


def _light(connection: psycopg.Connection[Any]) -> None:
    connection.execute(
        "INSERT INTO service_config (host, service, prio) "
        "VALUES ('*', 'gripe_triage', 1) "
        "ON CONFLICT (host, service) DO UPDATE SET prio = EXCLUDED.prio"
    )


@pytest.fixture
def content(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Content:
    _registry(content_db)
    _light(content_db)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setattr(read, "reader", lambda conn: Content(conn, actor=ACTOR))
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(content_db))
    _forbid_old(store, monkeypatch)
    content_db.execute("SET LOCAL lock_timeout = '5s'")
    for table in OLD_TABLES:
        content_db.execute(f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test")
    return Content(content_db, actor=ACTOR)


def _gripe(
    content: Content,
    state: str,
    *,
    tags: tuple[str, ...] = (),
    data: dict[str, Any] | None = None,
) -> int:
    row = content.put(
        "gripe",
        title=f"probe {state}",
        text="probe",
        tags=[f"STATUS:{state}", *tags],
        data={"dup_parents": []} if data is None else data,
    )
    return row.id


def _held(content: Content, ids: list[int]) -> dict[int, datetime]:
    return gripe_claim.held(content, ids)


class _Recorder:
    """Stands in for the model call: records each prompt, answers nothing."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> Any:
        self.prompts.append(prompt)
        raise AssertionError("the core pass must stop before the model call")


@pytest.fixture
def cohort(content: Content, content_db: psycopg.Connection[Any]) -> dict[str, int]:
    """Gripes the claim arms take, and gripes they must leave alone."""
    fresh = _gripe(content, "open", data={})
    aged = _gripe(content, "open", data={})
    seed_age(content_db, record=aged, by=timedelta(hours=3))
    flooding = _gripe(content, "open", tags=("flood",))
    return {
        "open": _gripe(content, "open"),
        "reopened": _gripe(content, "open", tags=("reopened",)),
        "aged": aged,
        "backfill": _gripe(content, "triaged"),
        # Not taken: fresh without dup_parents, a flood inside its hour,
        # a gripe at the miss cap, one fully triaged, one closed.
        "fresh": fresh,
        "flooding": flooding,
        "stalled": _gripe(
            content,
            "open",
            data={"dup_parents": [], "pipeline": {"triage_misses": gt._MISS_LIMIT}},
        ),
        "triaged": _gripe(
            content,
            "triaged",
            tags=("fix:code",),
            data={"dup_parents": [], "dispatch": {"severity": 2}},
        ),
        "closed": _gripe(content, "done"),
    }


TAKEN = ("open", "reopened", "aged", "backfill")


def test_the_claim_arms_take_the_untriaged_gripes_and_only_those(
    store: Store, content: Content, cohort: dict[str, int]
) -> None:
    opened = gt._claim_batch(store, 40)
    backfill = gt._claim_backfill(store, 40)
    # Reopened first, then oldest.
    assert [i for i, _ in opened][0] == cohort["reopened"]
    assert sorted(i for i, _ in opened) == sorted(
        cohort[k] for k in ("open", "reopened", "aged")
    )
    assert [i for i, _ in backfill] == [cohort["backfill"]]
    held = _held(content, list(cohort.values()))
    assert sorted(held) == sorted(cohort[k] for k in TAKEN)
    for i, stamp in [*opened, *backfill]:
        assert held[i] == datetime.fromisoformat(stamp)
        assert held[i] > datetime.now(UTC) + timedelta(minutes=gt._CLAIM_MINUTES - 1)
    # A held gripe is not a candidate again.
    assert gt._claim_batch(store, 40) == []
    assert gt._claim_backfill(store, 40) == []


def test_a_copied_claim_stamp_is_ignored(store: Store, content: Content) -> None:
    """A gripe mid-claim at the copy keeps ``pipeline.claimed_at`` in its
    copied state; only the expiring tag is a lease on core."""
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    gid = _gripe(
        content, "open", data={"dup_parents": [], "pipeline": {"claimed_at": now}}
    )
    assert [i for i, _ in gt._claim_batch(store, 40)] == [gid]


def test_an_expired_claim_is_taken_again(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    gid = _gripe(content, "open")
    (first,) = gt._claim_batch(store, 40)
    seed_expired_tagging(
        content_db,
        record=gid,
        tag=gripe_claim.HOLDER,
        at=datetime.now(UTC) - timedelta(minutes=1),
    )
    (again,) = gt._claim_batch(store, 40)
    assert again[0] == gid and again[1] != first[1]
    # The first holder's release leaves the new lease alone.
    stale = gt.ClaimedGripe(
        ref_id=gid,
        title="",
        body="",
        created_at=datetime.now(UTC),
        tags=frozenset(),
        dup_parents=(),
        dup_checked=frozenset(),
        dup_count=0,
        reopened=False,
        filed_by_owner=False,
        claim_stamp=first[1],
    )
    assert gt._release_leases(store, [stale]) == 0
    assert gid in _held(content, [gid])


def test_release_frees_the_claim_and_leaves_hash_and_work_alone(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    cohort: dict[str, int],
) -> None:
    ids = [cohort[k] for k in TAKEN]
    hashes = {r.id: r.hash for r in content.get(ids)}
    leased = gt._claim_batch(store, 40) + gt._claim_backfill(store, 40)
    assert {r.id: r.hash for r in content.get(ids)} == hashes
    gripes = gt._batch_rows(store, leased, backfill={cohort["backfill"]})
    assert gt._release_leases(store, gripes) == len(ids)
    assert _held(content, ids) == {}
    assert {r.id: r.hash for r in content.get(ids)} == hashes
    assert all(derive_work_rows(content_db, i) == [] for i in ids)
    # Once the holder's tag record exists (its first use queues its own
    # derive work), a claim and release queue nothing at all.
    work = data_counts(content_db)["work"]
    leased = gt._claim_batch(store, 40) + gt._claim_backfill(store, 40)
    assert sorted(i for i, _ in leased) == sorted(ids)
    assert gt._release_core(store, leased) == len(ids)
    assert data_counts(content_db)["work"] == work
    assert {r.id: r.hash for r in content.get(ids)} == hashes


def test_the_batch_is_read_from_core(
    store: Store, content: Content, cohort: dict[str, int]
) -> None:
    gid = cohort["reopened"]
    content.put("gripe_comment", under=gid, text="Reto 2026-12-01: keep it")
    content.tag(gid, add=["project:viewer", "user:reto"])
    keeper = cohort["open"]
    content.link(keeper, "supersedes", cohort["closed"])
    leased = gt._claim_batch(store, 40) + gt._claim_backfill(store, 40)
    gripes = {
        g.ref_id: g
        for g in gt._batch_rows(store, leased, backfill={cohort["backfill"]})
    }
    assert [g for g in gripes] == [i for i, _ in leased]
    g = gripes[gid]
    assert g.title == "probe open" and g.body == "probe"
    assert g.reopened and g.ruled and g.filed_by_owner
    assert g.project == "viewer"
    assert "OPEN:reopened" in g.tags
    assert g.claim_stamp == dict(leased)[gid]
    assert gripes[keeper].dup_count == 1
    assert gripes[cohort["backfill"]].backfill
    assert not gripes[cohort["aged"]].ruled
    gt._release_leases(store, list(gripes.values()))


def test_the_pass_claims_releases_and_stands_down_before_the_model(
    store: Store, content: Content, cohort: dict[str, int]
) -> None:
    model = _Recorder()
    res = gt.run_gripe_triage_pass(store, llm=model, notify=False)
    assert model.prompts == []
    assert res.claimed == len(TAKEN) and res.ok == 0 and res.failed == 0
    assert res.report_only
    assert res.extra["released"] == len(TAKEN)
    assert res.extra["read"] == len(TAKEN)
    assert res.extra["stood_down"] == (
        f"gripe: {gt.CORE_STOOD_DOWN} has not moved to the new layout; stood down."
    )
    assert _held(content, list(cohort.values())) == {}


def test_the_old_tables_are_gone_for_the_test(
    content: Content, content_db: psycopg.Connection[Any]
) -> None:
    for table in OLD_TABLES:
        with pytest.raises(psycopg.errors.UndefinedTable), content_db.transaction():
            content_db.execute(f"SELECT 1 FROM public.{table} LIMIT 1")


@pytest.fixture
def second() -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(db._active_dsn(), connect_timeout=5) as connection:
        yield connection
        connection.rollback()


def test_a_second_pass_claims_none_while_the_first_holds_them(
    store: Store,
    content_db: psycopg.Connection[Any],
    second: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two connections: the gripes and the light are committed, so both see
    them. While the first holds its claim transaction open, the second skips
    the locked gripes; once it commits, the second reads the leases."""
    _registry(content_db)
    _light(content_db)
    first = Content(content_db, actor=ACTOR)
    ids = [_gripe(first, "open") for _ in range(3)]
    content_db.commit()
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setattr(read, "reader", lambda conn: Content(conn, actor=ACTOR))
    _forbid_old(store, monkeypatch)
    on: list[psycopg.Connection[Any]] = [content_db]
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(on[0]))
    second.execute("SET lock_timeout = '5s'")

    # The first pass's claim transaction is open (a savepoint in it).
    content_db.execute("SELECT 1")
    won = gt._claim_batch(store, 40)
    assert sorted(i for i, _ in won) == sorted(ids)

    on[0] = second
    model = _Recorder()
    res = gt.run_gripe_triage_pass(store, llm=model, notify=False)
    assert res.claimed == 0 and model.prompts == []
    second.commit()

    content_db.commit()
    res = gt.run_gripe_triage_pass(store, llm=model, notify=False)
    assert res.claimed == 0 and model.prompts == []
    assert sorted(_held(Content(second, actor=ACTOR), ids)) == sorted(ids)
    second.commit()

    on[0] = content_db
    assert gt._release_core(store, won) == len(ids)
    content_db.commit()


# ── review-1 reproductions ────────────────────────────────────────────────


def test_a_release_never_removes_a_lease_taken_after_it_read(
    content_db: psycopg.Connection[Any],
    second: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 1, blocker 1: worker A reads its own lease, pauses, the lease
    expires and worker B claims the gripe and commits; A must not then
    remove B's lease. A locks before it reads, so B skips the gripe while A
    releases, or B's lease survives A."""
    _registry(content_db)
    gid = _gripe(Content(content_db, actor=ACTOR), "open")
    content_db.commit()
    content_db.execute("SET lock_timeout = '5s'")
    second.execute("SET lock_timeout = '5s'")
    second.commit()
    a = Content(second, actor=ACTOR)
    b = Content(content_db, actor=ACTOR)
    until = datetime.now(UTC) + timedelta(minutes=30)
    with second.transaction():
        leases = gripe_claim.claim(a, [gid], until=until)
    assert list(leases) == [gid]

    original = gripe_claim.held
    read_done, resume = threading.Event(), threading.Event()
    worker: list[threading.Thread] = []

    def pausing(content: Content, ids: Any, holder: str = gripe_claim.HOLDER) -> Any:
        found = original(content, ids, holder)
        if worker and threading.current_thread() is worker[0]:
            read_done.set()
            resume.wait(10)
        return found

    monkeypatch.setattr(gripe_claim, "held", pausing)
    released: list[int] = []
    errors: list[BaseException] = []

    def release() -> None:
        try:
            with second.transaction():
                released.append(gripe_claim.release(a, leases))
        except BaseException as error:
            # Recorded for the main thread's assert, then re-raised so the
            # thread still dies loudly (threading.excepthook).
            errors.append(error)
            raise

    worker.append(threading.Thread(target=release))
    worker[0].start()
    try:
        assert read_done.wait(10)
        # A's lease runs out while A is paused; B tries to take the gripe.
        seed_expired_tagging(
            content_db,
            record=gid,
            tag=gripe_claim.HOLDER,
            at=datetime.now(UTC) - timedelta(seconds=1),
        )
        with content_db.transaction():
            won = gripe_claim.claim(b, [gid], until=until + timedelta(minutes=1))
        content_db.commit()
    finally:
        resume.set()
        worker[0].join(10)
    assert not errors, errors
    after = gripe_claim.held(Content(content_db, actor=ACTOR), [gid])
    content_db.commit()
    assert won == {} or after.get(gid) == won[gid]


def test_a_failing_backfill_leaves_no_open_lease(
    store: Store,
    content: Content,
    cohort: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 1, blocker 2: the open arm's leases commit before the backfill
    arm runs; a backfill failure must still release them."""
    taken: list[list[tuple[int, str]]] = []
    claim_batch = gt._claim_batch

    def spy(s: Store, limit: int) -> list[tuple[int, str]]:
        taken.append(claim_batch(s, limit))
        return taken[-1]

    def broken(s: Store, limit: int) -> list[tuple[int, str]]:
        raise RuntimeError("backfill failed")

    monkeypatch.setattr(gt, "_claim_batch", spy)
    monkeypatch.setattr(gt, "_claim_backfill", broken)
    with pytest.raises(RuntimeError, match="backfill failed"):
        gt.run_gripe_triage_pass(store, llm=_Recorder(), notify=False)
    assert taken and taken[0]
    assert _held(content, list(cohort.values())) == {}


def _ask(
    content: Content, gid: int, *, answer: str = "answer: keep it", link: bool
) -> int:
    ask = content.put(
        "todo",
        title=f"ruling for gr{gid}",
        text="which way?",
        tags=["STATUS:done"],
        data={"digest": gt._DIGEST_META, "ask_of": str(gid)},
    )
    content.put("todo_comment", under=ask.id, text=answer)
    if link:
        content.link(gid, "blocked-by", ask.id)
    return ask.id


def test_an_answered_ask_settles_the_gripe_linked_or_not(
    store: Store, content: Content
) -> None:
    """Review 1, blocker 3: a terminal ask with ``ask_of`` and an answer
    settles its gripe on the old layout with or without a blocked-by edge."""
    unlinked = _gripe(content, "open", tags=("reto:ask",))
    linked = _gripe(content, "open", tags=("reto:ask",))
    asked = _gripe(content, "open", tags=("reto:ask",))
    _ask(content, unlinked, link=False)
    _ask(content, linked, link=True)
    content.put(
        "todo",
        title="still open",
        tags=["STATUS:open"],
        data={"digest": gt._DIGEST_META, "ask_of": str(asked)},
    )
    leased = gt._claim_batch(store, 40)
    gripes = {g.ref_id: g for g in gt._batch_rows(store, leased)}
    assert gripes[unlinked].ruled
    assert gripes[linked].ruled
    assert not gripes[asked].ruled
    gt._release_leases(store, list(gripes.values()))


def test_a_title_edit_does_not_redate_an_old_body_ruling(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    """Review 1, should-fix 6: a body ruling older than a fresh question
    stays older when only the title is edited afterwards; a body edit that
    writes a ruling after the question does settle it."""
    old = _gripe(content, "open")
    content.edit(old, text="Reto 2026-11-01: ruled before")
    seed_age(content_db, record=old, by=timedelta(hours=2))
    content.tag(old, add=["reto:ask"])
    content.edit(old, title="retitled after the question")
    fresh = _gripe(content, "open", tags=("reto:ask",))
    seed_age(content_db, record=fresh, by=timedelta(hours=2), namespace="reto")
    content.edit(fresh, text="Reto 2026-12-09: ruled after")
    leased = gt._claim_batch(store, 40)
    gripes = {g.ref_id: g for g in gt._batch_rows(store, leased)}
    assert not gripes[old].ruled
    assert gripes[fresh].ruled
    gt._release_leases(store, list(gripes.values()))


def test_only_the_owner_is_owner_filed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review 1, should-fix 5: a named user is the owner only by handle."""
    monkeypatch.setenv("PRECIS_OWNER", "reto")
    assert gt.core_set_by("user") == "user"
    assert gt.core_set_by("user:reto") == "user"
    assert gt.core_set_by("user:mallory") == "user:mallory"
    assert gt.core_set_by("agent") == "agent"

    def owner(created_by: str) -> bool:
        return gt._filed_by_owner(
            set_by=gt.core_set_by(created_by), tags=frozenset(), body="probe"
        )

    assert owner("user:reto") and owner("user")
    assert not owner("user:mallory") and not owner("unknown")


class _Rows:
    """Content for ``read.records``: every asked id is a record."""

    def get(self, ids: Any, follow: bool = True) -> list[Any]:
        return [SimpleNamespace(id=i) for i in ids]


@pytest.mark.parametrize(
    ("old", "new", "changed", "excused"),
    [
        # A new core gripe beside an unchanged one that vanished.
        ([(1, False), (2, False)], [(2, False), (3, False)], {3}, False),
        # Both differing gripes changed on core.
        ([(1, False), (2, False)], [(2, False), (3, False)], {1, 3}, True),
        # A wrong reopened flag on an unchanged gripe.
        ([(1, True)], [(1, False), (3, False)], {3}, False),
        # The same flag change on a gripe that changed on core.
        ([(1, True)], [(1, False), (3, False)], {1, 3}, True),
        # Shared unchanged candidates reordered.
        ([(1, False), (2, False)], [(2, False), (1, False), (4, False)], {4}, False),
    ],
)
def test_one_changed_gripe_never_excuses_the_others(
    monkeypatch: pytest.MonkeyPatch,
    old: list[tuple[int, bool]],
    new: list[tuple[int, bool]],
    changed: set[int],
    excused: bool,
) -> None:
    """Review 1, blocker 4: each differing candidate is checked on its own."""
    monkeypatch.setattr(
        check,
        "_gripes_changed",
        lambda content, rows, copied_at: all(r.id in changed for r in rows),
    )
    reason = gripe_triage_check._triage_candidate_reasons(
        check.Inputs(copied_at=datetime.now(UTC)),
        {},
        old,
        new,
        # Sound: read.records only calls ``get``, and the connection is unused.
        cast("Content", _Rows()),
        cast("psycopg.Connection[Any]", None),
    )
    assert (reason == check.GRIPE_CHANGED) is excused
    assert reason in (None, check.GRIPE_CHANGED)
