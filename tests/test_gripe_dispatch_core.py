"""``gripe_dispatch`` with gripes, todos and jobs on core.

The pass picks its gripes from core content, refuses a gripe that already
has a chain, mints the chain on core and reads its queue supply from
``job.run``, never through the old store doors or the old tables: each Store
door fails the test and the old content tables are renamed away for the
test's transaction, so raw SQL on them fails too.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Holder, Record
from mcp_dispatch_pg.registry import link_type_put

from precis import jobapi, jobrun
from precis.plans import templates
from precis.store import Store
from precis.testing import jobrun as job_fixtures
from precis.testing.content import (
    ACTOR,
    register_type,
    registry_rows,
    seed_age,
    seed_tag_set_at,
)
from precis.testing.jobrun import job_store_connection as job_store_connection
from precis.todocore import comments, read, status, write
from precis.workers import gripe_dispatch as gd

pytestmark = pytest.mark.db

#: The old content tables, renamed away for each test's transaction.
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")
SETTLED = timedelta(hours=1)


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


@pytest.fixture
def content(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Content:
    """Core todos, gripes and ``job.run``, with every old door shut."""
    connection = job_store_connection
    types = registry_rows(connection)
    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
    ):
        if slug not in types:
            register_type(connection, type=slug, code=code)
    edges = registry_rows(connection, links=True)
    for slug in ("related-to", "blocked-by", "fixes"):
        if slug not in edges:
            link_type_put(connection, slug=slug)
    for actor in (jobapi.WORKER_ACTOR, "system", write.EVENT_ACTOR):
        job_fixtures.seed_actor(connection, actor)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setattr(jobapi, "SWITCH_BLOCKERS", {})
    monkeypatch.setattr(read, "reader", lambda conn: Content(conn, actor=ACTOR))
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(connection))
    monkeypatch.setattr(gd, "gripe_dispatch_enabled", lambda *a, **k: True)
    _forbid_old(store, monkeypatch)
    connection.execute("SET LOCAL lock_timeout = '5s'")
    for table in OLD_TABLES:
        connection.execute(f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test")
    return Content(connection, actor=ACTOR)


@pytest.fixture
def gripe(
    content: Content, job_store_connection: psycopg.Connection[Any]
) -> Callable[..., int]:
    """Make a gripe whose triage, fix tag and filing are an hour old."""

    def make(
        *tags: str,
        state: str = "triaged",
        settled: bool = True,
        title: str = "probe",
    ) -> int:
        row = content.put(
            "gripe", title=title, text="the report", tags=[f"STATUS:{state}", *tags]
        )
        if settled:
            connection = job_store_connection
            seed_age(connection, record=row.id, by=SETTLED)
            seed_age(connection, record=row.id, by=SETTLED, namespace="STATUS")
            for tag in tags:
                seed_tag_set_at(
                    connection,
                    record=row.id,
                    tag=tag,
                    at=datetime.now(UTC) - SETTLED,
                )
        return row.id

    return make


def _picked(store: Store, limit: int = 10) -> list[int]:
    return [c.gripe_id for c in gd.candidates(store, limit)]


def _roots(content: Content, gripe: int) -> list[int]:
    ends = read.records(
        content, [e.dst for e in content.links(gripe, types="related-to") if e.dst]
    )
    return sorted(id for id, row in ends.items() if row.type == "todo")


def _comments(content: Content, id: int) -> list[str]:
    return [str(r.text) for r in comments.pieces(content, id, "gripe_comment")]


def _pass(store: Store, monkeypatch: pytest.MonkeyPatch) -> Any:
    """One dispatch pass; the tick's own enqueue and the breaker are other lanes."""
    from precis.workers.job_types import plan_dispatch

    monkeypatch.setattr(plan_dispatch, "enqueue_roots", lambda *a, **k: None)
    monkeypatch.setattr(gd, "build_queue_supply", lambda *a, **k: (4, 0), raising=True)
    return gd.run_gripe_dispatch_pass(store)


def test_a_triaged_gripe_is_picked_and_gets_one_chain(
    store: Store,
    content: Content,
    gripe: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gid = gripe("fix:code")
    assert _picked(store) == [gid]

    result = _pass(store, monkeypatch)

    assert result.ok == 1 and result.failed == 0
    minted = result.extra["minted"]
    assert [m["gripe"] for m in minted] == [gid]
    assert _roots(content, gid) == [minted[0]["root"]]
    assert any(c.startswith("dispatch: minted") for c in _comments(content, gid))


def test_a_second_pass_mints_nothing(
    store: Store,
    content: Content,
    gripe: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gid = gripe("fix:code")
    first = _pass(store, monkeypatch)
    assert len(first.extra["minted"]) == 1

    assert _picked(store) == []
    again = _pass(store, monkeypatch)

    assert again.extra["minted"] == []
    assert len(_roots(content, gid)) == 1


def test_only_a_settled_triaged_fix_gripe_with_no_work_on_it_is_picked(
    store: Store, content: Content, gripe: Callable[..., int]
) -> None:
    picked = gripe("fix:code")
    parked = gripe("fix:code", state="parked")
    done = gripe("fix:code", state="done")
    unfixable = gripe()
    held = gripe("fix:code", "hold:no-dispatch")
    fresh = gripe("fix:code", settled=False)
    elsewhere = gripe("fix:code", "project:autocatpath")
    chained = gripe("fix:code")
    templates.mint_gripe_fix_direct(store, gripe_id=chained)
    blocker = gripe(state="open")
    blocked = gripe("fix:code")
    content.link(blocked, "blocked-by", blocker)
    finished = gripe(state="done")
    unblocked = gripe("fix:code")
    content.link(unblocked, "blocked-by", finished)

    assert set(_picked(store)) == {picked, unblocked}
    assert not {
        parked,
        done,
        unfixable,
        held,
        fresh,
        elsewhere,
        chained,
        blocked,
    } & set(_picked(store))


def test_a_live_fixes_todo_holds_a_gripe_and_a_closed_one_does_not(
    store: Store, content: Content, gripe: Callable[..., int]
) -> None:
    held = gripe("fix:code")
    freed = gripe("fix:code")
    live = content.put("todo", title="hand fix", tags=["STATUS:open"])
    closed = content.put("todo", title="old fix", tags=["STATUS:done"])
    content.link(live.id, "fixes", held)
    content.link(closed.id, "fixes", freed)

    assert _picked(store) == [freed]


def test_the_guard_refuses_a_gripe_that_already_has_a_chain(
    store: Store, content: Content, gripe: Callable[..., int]
) -> None:
    gid = gripe("fix:code")
    first = gd.mint_once(store, gid)
    assert _roots(content, gid) == [first.root_id]

    with pytest.raises(gd.ChainExists, match=f"td{first.root_id}"):
        gd.mint_once(store, gid)

    assert _roots(content, gid) == [first.root_id]


def test_the_mint_runs_under_the_gripes_advisory_lock(
    store: Store,
    content: Content,
    gripe: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gid = gripe("fix:code")
    order: list[str] = []
    real_lock = gd.try_xact_advisory_lock

    @contextmanager
    def lock(dsn: str, key: int, **kwargs: Any) -> Iterator[bool]:
        order.append(f"lock {kwargs['text_key']}")
        with real_lock(dsn, key, **kwargs) as got:
            yield got
        order.append("unlock")

    real_mint = gd.mint_gripe_fix_direct

    def mint(*args: Any, **kwargs: Any) -> Any:
        order.append("mint")
        return real_mint(*args, **kwargs)

    monkeypatch.setattr(gd, "try_xact_advisory_lock", lock)
    monkeypatch.setattr(gd, "mint_gripe_fix_direct", mint)

    gd.mint_once(store, gid)

    assert order == [f"lock gr{gid}", "mint", "unlock"]


def test_a_mint_that_finds_the_lock_taken_does_not_mint(
    store: Store,
    content: Content,
    gripe: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gid = gripe("fix:code")

    @contextmanager
    def taken(dsn: str, key: int, **kwargs: Any) -> Iterator[bool]:
        yield False

    monkeypatch.setattr(gd, "try_xact_advisory_lock", taken)
    monkeypatch.setattr(
        gd,
        "mint_gripe_fix_direct",
        lambda *a, **k: pytest.fail("minted while another worker held the lock"),
    )

    with pytest.raises(gd.MintBusy):
        gd.mint_once(store, gid)


def _running(connection: psycopg.Connection[Any], host: str, job_type: str) -> int:
    number, _ = jobrun.put(
        connection,
        job_type,
        "ssh_node",
        jobapi.WORKER_ACTOR,
        idem_key=f"{host}-{job_type}-{id(object())}",
    )
    assert jobrun.take(
        connection, number, Holder(host, "worker", "boot"), timedelta(minutes=5)
    )
    return number


def test_queue_supply_comes_from_job_run_rows(
    store: Store,
    content: Content,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.workers.executors import _common as claims

    connection = job_store_connection
    monkeypatch.setattr(
        claims, "advertised_by_host", lambda conn: {"maple": {"builder"}}
    )
    todo = content.put("todo", title="build", tags=["STATUS:open"])
    done = content.put("todo", title="landed", tags=["STATUS:done"])
    free_before, queued_before = gd.build_queue_supply(store)
    assert queued_before == 0

    for parent in (todo.id, done.id):
        number, _ = jobrun.put(
            connection,
            "run_slice",
            "ssh_node",
            jobapi.WORKER_ACTOR,
            parent=parent,
            idem_key=f"queued-{parent}",
        )
        assert number
    _running(connection, "maple", "run_slice")
    _running(connection, "maple", "science")
    _running(connection, "cedar", "science")

    free, queued = gd.build_queue_supply(store)

    assert queued == 1
    assert free_before - free == 2
    assert gd.running_build_counts(store, "maple") == {"run_slice": 1, "science": 1}
    assert gd.plan_idle_hours(store, [todo.id]) < 1.0


def test_the_pass_names_the_missing_half_when_only_gripes_are_on_core(
    store: Store,
    content: Content,
    gripe: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,gripe")
    with pytest.raises(gd.LayoutMismatch, match="todo"):
        gd.run_gripe_dispatch_pass(store)

    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.delenv("PRECIS_JOB_RUN")
    with pytest.raises(gd.LayoutMismatch, match="PRECIS_JOB_RUN"):
        gd.run_gripe_dispatch_pass(store)


def test_the_status_and_roots_of_a_minted_chain_are_core_rows(
    store: Store, content: Content, gripe: Callable[..., int]
) -> None:
    gid = gripe("fix:code")
    mint = gd.mint_once(store, gid)
    root = read.one(content, mint.root_id)
    assert isinstance(root, Record)
    assert "plan-root" in root.tags and status.status(root) == "open"


def test_a_gripe_routed_to_the_coordinator_gets_an_ask_and_a_hold_on_core(
    store: Store,
    content: Content,
    gripe: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gid = gripe("fix:code")
    monkeypatch.setattr(
        gd._route, "coordinator_route", lambda *a, **k: "asks to write a deny path"
    )

    result = _pass(store, monkeypatch)

    [routed] = result.extra["routed"]
    assert routed["gripe"] == gid and result.extra["minted"] == []
    ask = read.one(content, routed["ask"])
    assert ask is not None and {"ask-coordinator", "ask-user"} <= set(ask.tags)
    assert [e.dst for e in content.links(ask.id, types="related-to")] == [gid]
    row = read.one(content, gid)
    assert row is not None and "hold:no-dispatch" in row.tags
    assert any(c.startswith("dispatch: routes") for c in _comments(content, gid))
    assert _picked(store) == []


def test_three_failed_mints_rescue_the_gripe_and_record_each_on_core(
    store: Store,
    content: Content,
    gripe: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gid = gripe("fix:code")
    rescued: list[int] = []

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("template refused")

    monkeypatch.setattr(gd, "mint_once", refuse)
    monkeypatch.setattr(
        gd, "_rescue_intake", lambda s, g, exc, fails: rescued.append(g)
    )

    for _ in range(3):
        assert _pass(store, monkeypatch).failed == 1

    failures = [
        c for c in _comments(content, gid) if c.startswith("dispatch: mint failed:")
    ]
    assert len(failures) == 3 and rescued == [gid]


def test_a_stalled_chain_gets_one_ask_and_a_stall_count_on_core(
    store: Store,
    content: Content,
    gripe: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gid = gripe("fix:code")
    mint = gd.mint_once(store, gid)
    monkeypatch.setattr(gd, "stall_hours", lambda s: 0)

    # No job was ever queued here (the tick's enqueue is another lane), so the
    # tick would read the doable build as waiting; a chain whose jobs ran and
    # ended reads as nothing live or held. Say that.
    from precis.workers.job_types import plan_dispatch

    monkeypatch.setattr(
        plan_dispatch, "live_and_held_nodes", lambda s, r: (set(), set())
    )
    parked = [c for c in gd.chains(store) if not c.live]
    assert [(c.root_id, c.plan_live, len(c.plan_ids)) for c in parked] == [
        (mint.root_id, False, 5)
    ]
    asked = gd.sweep_stalled(store, parked)

    [one] = asked
    assert one["root"] == mint.root_id and one["stalls"] == 1
    ask = read.one(content, one["ask"])
    assert ask is not None and "ask-user" in ask.tags and ask.parent == mint.root_id
    build = mint.ids["build"]
    assert [e.dst for e in content.links(build, types="blocked-by")][-1] == ask.id
    gripe_row = read.one(content, gid)
    assert gripe_row is not None and "chain-stalls:1" in gripe_row.tags
    assert any("chain" in c and "stalled" in c for c in _comments(content, gid))
    # The open ask keeps the chain out of the next sweep.
    assert gd.sweep_stalled(store, [c for c in gd.chains(store) if not c.live]) == []


SHA = "a" * 40


def _moot(gripe: Callable[..., int], content: Content, *, sha: str = SHA) -> int:
    gid = gripe("fix:code", "origin:ci-watch")
    content.put(
        "gripe_comment",
        under=gid,
        text=f"moot: gr{gid} already fixed by {sha} — plan dropped (td1)",
    )
    return gid


def test_a_moot_ci_gripe_is_resolved_once_and_never_re_minted_on_core(
    store: Store,
    content: Content,
    gripe: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gid = _moot(gripe, content)
    assert _picked(store) == []
    monkeypatch.setattr(gd, "_sha_on_main", lambda s, sha: True)

    assert gd.resolve_moot_gripes(store) == [{"gripe": gid, "sha": SHA[:9]}]

    row = read.one(content, gid)
    assert row is not None and status.status(row) == "auto_verify"
    assert gd.resolve_moot_gripes(store) == []


def test_a_moot_sha_nobody_answers_for_waits_an_hour_on_core(
    store: Store,
    content: Content,
    gripe: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gid = _moot(gripe, content)
    monkeypatch.setattr(gd, "_sha_on_main", lambda s, sha: None)

    assert gd.resolve_moot_gripes(store) == []
    row = read.one(content, gid)
    assert row is not None and read.text(row, gd.MOOT_RECHECK_META)
    asked: list[str] = []
    monkeypatch.setattr(gd, "_sha_on_main", lambda s, sha: asked.append(sha))
    assert gd.resolve_moot_gripes(store) == [] and asked == []


def test_two_workers_in_two_connections_mint_one_chain(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Committed data and the real pool: the record lock serializes the mints."""
    from concurrent.futures import ThreadPoolExecutor

    connection = job_store_connection
    types = registry_rows(connection)
    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
    ):
        if slug not in types:
            register_type(connection, type=slug, code=code)
    edges = registry_rows(connection, links=True)
    for slug in ("related-to", "blocked-by", "fixes"):
        if slug not in edges:
            link_type_put(connection, slug=slug)
    for actor in (jobapi.WORKER_ACTOR, "system", write.EVENT_ACTOR):
        job_fixtures.seed_actor(connection, actor)
    row = Content(connection, actor=ACTOR).put(
        "gripe", title="probe", text="the report", tags=["STATUS:triaged", "fix:code"]
    )
    connection.commit()
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setattr(jobapi, "SWITCH_BLOCKERS", {})

    def worker() -> str:
        try:
            return f"td{gd.mint_once(store, row.id).root_id}"
        except gd.ChainExists as exists:
            return f"held {exists.todo_ids}"
        except gd.MintBusy:
            return "held busy"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [
            f.result(timeout=60) for f in [pool.submit(worker) for _ in range(2)]
        ]

    minted = [o for o in outcomes if o.startswith("td")]
    held = [o for o in outcomes if o.startswith("held")]
    assert len(minted) == 1 and len(held) == 1, outcomes
    found = Content(connection, actor=ACTOR).links(
        row.id, types="related-to", incoming=True
    )
    assert len(found) == 1


def test_a_moot_gripe_reopened_on_a_second_connection_stays_reopened(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sha check is a network call between the candidate read and the
    resolve; a second connection reopens the gripe inside it. The resolve
    re-reads under the record lock and leaves the gripe as that connection
    left it."""
    connection = job_store_connection
    types = registry_rows(connection)
    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
    ):
        if slug not in types:
            register_type(connection, type=slug, code=code)
    edges = registry_rows(connection, links=True)
    for slug in ("related-to", "blocked-by", "fixes"):
        if slug not in edges:
            link_type_put(connection, slug=slug)
    for actor in (jobapi.WORKER_ACTOR, "system", write.EVENT_ACTOR):
        job_fixtures.seed_actor(connection, actor)
    core = Content(connection, actor=ACTOR)
    row = core.put(
        "gripe",
        title="probe",
        text="the report",
        tags=["STATUS:triaged", "origin:ci-watch", "fix:code"],
    )
    seed_age(connection, record=row.id, by=SETTLED, namespace="STATUS")
    core.put(
        "gripe_comment",
        under=row.id,
        text=f"moot: gr{row.id} already fixed by {SHA} — plan dropped (td1)",
    )
    connection.commit()
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setattr(jobapi, "SWITCH_BLOCKERS", {})

    def sha_check_while_reopened(s: Store, sha: str) -> bool:
        assert store.dsn is not None
        with psycopg.connect(store.dsn) as other:
            theirs = Content(other, actor=ACTOR)
            theirs.tag(row.id, add=["STATUS:open"])
            theirs.put("gripe_comment", under=row.id, text="reopened: still happens")
        return True

    monkeypatch.setattr(gd, "_sha_on_main", sha_check_while_reopened)

    assert gd.resolve_moot_gripes(store) == []

    after = read.one(Content(connection, actor=ACTOR), row.id)
    assert after is not None and status.status(after) == "open"
    texts = [
        str(p.text)
        for p in comments.pieces(
            Content(connection, actor=ACTOR), row.id, "gripe_comment"
        )
    ]
    assert not any(t.startswith("resolved:") for t in texts)


def test_comments_are_read_only_for_the_gripes_whose_rules_need_them(
    store: Store,
    content: Content,
    gripe: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.todocore import gripe_queue

    plain = gripe("fix:code")
    signature = gripe("fix:code", "origin:ci-watch")
    read_for: list[int] = []
    real = gripe_queue.comments.pieces

    def spy(c: Content, root: int, kind: str, **kw: Any) -> Any:
        read_for.append(root)
        return real(c, root, kind, **kw)

    monkeypatch.setattr(gripe_queue.comments, "pieces", spy)

    assert set(_picked(store)) == {plain, signature}
    assert read_for == [signature]


def _seed_core_registry(connection: psycopg.Connection[Any]) -> None:
    types = registry_rows(connection)
    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
    ):
        if slug not in types:
            register_type(connection, type=slug, code=code)
    edges = registry_rows(connection, links=True)
    for slug in ("related-to", "blocked-by", "fixes"):
        if slug not in edges:
            link_type_put(connection, slug=slug)
    for actor in (jobapi.WORKER_ACTOR, "system", write.EVENT_ACTOR):
        job_fixtures.seed_actor(connection, actor)


@pytest.mark.parametrize("change", ["reopen", "no-autoclose"])
def test_a_moot_gripe_changed_after_sha_verdict_before_writer_lock_stays_unchanged(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """After ``_sha_on_main`` returns True and before the writer acquires its
    record lock, a second connection mutates the gripe (reopens it or adds
    ``hold:no-autoclose``). The moot predicate re-check and the write run
    inside one ``todocore.verify.move`` transaction, so the writer locks once,
    sees the mutation, refuses the move, and leaves no ``resolved:`` comment."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    connection = job_store_connection
    _seed_core_registry(connection)
    core = Content(connection, actor=ACTOR)
    row = core.put(
        "gripe",
        title="probe",
        text="the report",
        tags=["STATUS:triaged", "origin:ci-watch", "fix:code"],
    )
    seed_age(connection, record=row.id, by=SETTLED, namespace="STATUS")
    core.put(
        "gripe_comment",
        under=row.id,
        text=f"moot: gr{row.id} already fixed by {SHA} — plan dropped (td1)",
    )
    connection.commit()
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setattr(jobapi, "SWITCH_BLOCKERS", {})

    sha_verdict_ready = threading.Event()
    writer_waiting = threading.Event()
    lock_calls: list[list[int]] = []
    real_lock = Content.lock

    def spy_lock(self: Content, ids: Any, **kwargs: Any) -> Any:
        if sha_verdict_ready.is_set():
            lock_calls.append(list(ids))
            writer_waiting.set()
        return real_lock(self, ids, **kwargs)

    def sha_verdict(s: Store, sha: str) -> bool:
        sha_verdict_ready.set()
        return True

    monkeypatch.setattr(Content, "lock", spy_lock)
    monkeypatch.setattr(gd, "_sha_on_main", sha_verdict)
    assert store.dsn is not None

    with ThreadPoolExecutor(max_workers=1) as pool:
        with psycopg.connect(store.dsn) as other:
            theirs = Content(other, actor=ACTOR)
            theirs.lock([row.id], wait=True)
            future = pool.submit(gd.resolve_moot_gripes, store)
            assert sha_verdict_ready.wait(timeout=10)
            assert writer_waiting.wait(timeout=10)
            if change == "reopen":
                theirs.tag(row.id, add=["STATUS:open"])
                theirs.put(
                    "gripe_comment", under=row.id, text="reopened: still happens"
                )
            else:
                theirs.tag(row.id, add=["hold:no-autoclose"])
            other.commit()
        resolved = future.result(timeout=10)

    assert resolved == []
    assert lock_calls == [[row.id]]
    after = read.one(Content(connection, actor=ACTOR), row.id)
    assert after is not None
    if change == "reopen":
        assert status.status(after) == "open"
    else:
        assert status.status(after) == "triaged"
        assert "hold:no-autoclose" in after.tags
    texts = [
        str(p.text)
        for p in comments.pieces(
            Content(connection, actor=ACTOR), row.id, "gripe_comment"
        )
    ]
    assert not any(t.startswith("resolved:") for t in texts)


def test_two_passes_routing_the_same_gripe_mint_one_coordinator_ask(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two concurrent dispatch passes both pick the same gripe for coordinator
    routing. Under the record lock, the second pass sees the hold and ask from
    the first, reports the gripe as held, and mints neither a second ask nor a
    second hold event."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from precis.workers.job_types import plan_dispatch

    connection = job_store_connection
    _seed_core_registry(connection)
    core = Content(connection, actor=ACTOR)
    row = core.put(
        "gripe",
        title="probe",
        text="edit scripts/ship",
        tags=["STATUS:triaged", "fix:code"],
    )
    seed_age(connection, record=row.id, by=SETTLED)
    seed_age(connection, record=row.id, by=SETTLED, namespace="STATUS")
    seed_tag_set_at(
        connection,
        record=row.id,
        tag="fix:code",
        at=datetime.now(UTC) - SETTLED,
    )
    connection.commit()
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setattr(jobapi, "SWITCH_BLOCKERS", {})
    monkeypatch.setattr(gd, "gripe_dispatch_enabled", lambda *a, **k: True)
    monkeypatch.setattr(plan_dispatch, "enqueue_roots", lambda *a, **k: None)
    monkeypatch.setattr(gd, "build_queue_supply", lambda *a, **k: (4, 0))
    monkeypatch.setattr(
        gd._route, "coordinator_route", lambda *a, **k: "asks to write a deny path"
    )

    barrier = threading.Barrier(2, timeout=10)
    real_report = gd._route_report

    def synced_report(s: Store, pick: Any) -> str:
        text = real_report(s, pick)
        barrier.wait()
        return text

    monkeypatch.setattr(gd, "_route_report", synced_report)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            f.result(timeout=30)
            for f in [pool.submit(gd.run_gripe_dispatch_pass, store) for _ in range(2)]
        ]

    routed = [r for r in results if r.extra.get("routed")]
    held = [r for r in results if r.extra.get("held")]
    assert len(routed) == 1 and len(held) == 1, [r.extra for r in results]
    assert routed[0].ok == 1 and routed[0].extra["routed"][0]["gripe"] == row.id
    assert held[0].ok == 0 and held[0].extra["held"] == [row.id]
    assert "routed" not in held[0].extra
    verify_core = Content(connection, actor=ACTOR)
    links = verify_core.links(row.id, types="related-to", incoming=True)
    assert len(links) == 1
    hold_events = [e for e in verify_core.history(row.id) if e.event == "hold"]
    assert len(hold_events) == 1


def test_coordinator_route_reports_held_when_existing_work_appears_before_lock(
    store: Store,
    content: Content,
    gripe: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If live work is linked to the gripe between candidate selection and
    coordinator routing's lock acquisition, routing refuses and reports held."""
    gid = gripe("fix:code")
    monkeypatch.setattr(
        gd._route, "coordinator_route", lambda *a, **k: "asks to write a deny path"
    )
    real_report = gd._route_report

    def link_work_before_route(s: Store, pick: Any) -> str:
        hand = content.put("todo", title="hand fix", tags=["STATUS:open"])
        content.link(hand.id, "fixes", pick.gripe_id)
        return real_report(s, pick)

    monkeypatch.setattr(gd, "_route_report", link_work_before_route)

    result = _pass(store, monkeypatch)

    assert result.ok == 0
    assert result.extra["held"] == [gid]
    assert "routed" not in result.extra
    after = read.one(content, gid)
    assert after is not None and "hold:no-dispatch" not in after.tags
    assert content.links(gid, types="related-to", incoming=True) == []


def test_queued_builds_excludes_direct_and_nested_todo_sourced_plans(
    store: Store,
    content: Content,
    gripe: Callable[..., int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queued ``run_slice`` parented directly on a live todo-sourced plan
    root, as well as one nested beneath it, must not consume a gripe slot."""
    from precis.workers.executors import _common as claims

    connection = job_store_connection
    monkeypatch.setattr(
        claims, "advertised_by_host", lambda conn: {"maple": {"builder"}}
    )
    source = content.put("todo", title="source todo", tags=["STATUS:open"])
    todo_root = content.put(
        "todo",
        title="todo plan root",
        tags=["STATUS:open", "plan-root"],
        data={"source_todo": str(source.id)},
    )
    content.link(todo_root.id, "related-to", source.id)
    nested_build = content.put(
        "todo",
        title="todo nested build",
        parent=todo_root.id,
        tags=["STATUS:open"],
        data={"op": {"type": "run_slice"}},
    )

    gid = gripe("fix:code")
    gripe_root = content.put(
        "todo", title="gripe plan root", tags=["STATUS:open", "plan-root"]
    )
    content.link(gripe_root.id, "related-to", gid)
    gripe_build = content.put(
        "todo",
        title="gripe nested build",
        parent=gripe_root.id,
        tags=["STATUS:open"],
        data={"op": {"type": "run_slice"}},
    )

    for label, parent in (
        ("direct-todo-root", todo_root.id),
        ("nested-todo-build", nested_build.id),
        ("gripe-build", gripe_build.id),
    ):
        number, _ = jobrun.put(
            connection,
            "run_slice",
            "ssh_node",
            jobapi.WORKER_ACTOR,
            parent=parent,
            idem_key=f"queued-{label}-{parent}",
        )
        assert number

    _, queued_excluding = gd.build_queue_supply(store, exclude_todo_chains=True)
    _, queued_all = gd.build_queue_supply(store, exclude_todo_chains=False)
    assert queued_excluding == 1
    assert queued_all == 3
