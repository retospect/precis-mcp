"""``gripe_validate`` with gripes and todos on core content.

The old gripe tables are frozen once the kinds move, so a pass must read
the verify cohort, holds and comments from core and write its closes,
notes, bounces and the user-verify ask there, never through the old
store doors or the old tables: each Store door fails the test, and the old
content tables are renamed away for the test's transaction, so raw SQL on
them fails too.
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record
from mcp_dispatch_pg.registry import link_type_put

from precis import jobapi
from precis import settings as psettings
from precis.cli import gripe as cli_gripe
from precis.plans import gates
from precis.store import Store
from precis.testing.content import ACTOR, register_type, registry_rows, seed_age
from precis.testing.jobrun import seed_actor
from precis.todocore import comments, read, status
from precis.utils import gripe_ops
from precis.workers.job_types import gripe_validate as gv

HEAD = "a" * 40
LANDED = ["b" * 40]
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


@pytest.fixture
def content(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Content:
    seed_actor(content_db, jobapi.WORKER_ACTOR)
    types = registry_rows(content_db)
    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
    ):
        if slug not in types:
            register_type(content_db, type=slug, code=code)
    if "related-to" not in registry_rows(content_db, links=True):
        link_type_put(content_db, slug="related-to")
    psettings.invalidate()
    psettings.set_setting(
        gates.PROD_HEAD_KEY,
        json.dumps(
            {"head": HEAD, "deployed_at": "2026-12-09T00:00:00Z", "landed": LANDED}
        ),
        store=store,
    )
    psettings.invalidate()
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setattr(read, "reader", lambda conn: Content(conn, actor=ACTOR))
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(content_db))
    _forbid_old(store, monkeypatch)
    content_db.execute("SET LOCAL lock_timeout = '5s'")
    for table in OLD_TABLES:
        content_db.execute(f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test")
    return Content(content_db, actor=ACTOR)


def _gripe(
    content: Content, state: str, *comments: str, tags: tuple[str, ...] = ()
) -> int:
    row = content.put(
        "gripe", title=f"probe {state}", text="probe", tags=[f"STATUS:{state}", *tags]
    )
    for text in comments:
        content.put("gripe_comment", under=row.id, text=text)
    return row.id


def _status(content: Content, id: int) -> str | None:
    return status.status(content.get(id)[0])


def _comments(content: Content, id: int) -> list[str]:
    return [str(r.text) for r in comments.pieces(content, id, "gripe_comment")]


def _todos(content: Content) -> list[Record]:
    rows = content.find(types="todo", limit=100)
    assert isinstance(rows, list)
    return rows


def test_worker_filing_is_visible_through_gripe_doors(
    store: Store, content: Content
) -> None:
    from precis.content.gripe import GripeHandler

    previous = _gripe(content, "done")
    gid = gripe_ops.file_gripe(
        store,
        "Worker found a recurring failure",
        tags=["project:port"],
        link=f"gripe:{previous}",
        rel="related-to",
    )
    assert gid is not None
    door = GripeHandler(store.pool, actor=ACTOR)
    assert door.search(tags=["project:port", "STATUS:open"]).result_ids == [gid]
    assert "Worker found a recurring failure" in door.get(id=f"gr{gid}").body
    assert content.links(gid, types="related-to")[0].dst == previous
    assert gripe_ops.file_gripe(store, "Invalid refile", link=f"td{previous}") is None
    assert door.search(tags=["STATUS:open"]).result_ids == [gid]


def test_worker_comments_and_resolves_on_core(store: Store, content: Content) -> None:
    gid = _gripe(content, "open")
    assert gripe_ops.comment_gripe(store, gid, "Reproduced on a copy")
    assert _status(content, gid) == "open"
    assert gripe_ops.resolve_gripe(store, gid, "resolved: verified the repair")
    assert _status(content, gid) == "done"
    assert _comments(content, gid) == [
        "Reproduced on a copy",
        "resolved: verified the repair",
    ]
    other = content.put("todo", text="A different kind").id
    assert not gripe_ops.comment_gripe(store, other, "wrong target")
    assert not gripe_ops.resolve_gripe(store, other, "wrong target")


def test_worker_unparks_once_and_removes_only_the_wake_condition(
    store: Store, content: Content
) -> None:
    gid = _gripe(content, "parked")
    content.edit(
        gid, data={"until": {"type": "date", "value": "2026-12-01"}, "keep": 1}
    )
    assert gripe_ops.unpark_gripe(store, gid, "unparked: date met")
    assert not gripe_ops.unpark_gripe(store, gid, "stale wake")
    assert _status(content, gid) == "open"
    assert content.get(gid)[0].data == {"keep": 1}
    [notice] = comments.pieces(content, gid, "gripe_comment")
    assert notice.text == "unparked: date met"
    assert isinstance(notice.data, dict) and notice.data["unpark_notice"] is True


def test_live_sha_closes_on_core_and_the_rest_stay(
    store: Store, content: Content
) -> None:
    live = _gripe(content, "verify", f"resolved: {HEAD[:9]} (main, release pending)")
    landed = _gripe(content, "auto_verify", f"fix-sha: {LANDED[0][:12]}")
    pending = _gripe(content, "verify", "resolved: d0d0d0d0d (main)")
    no_sha = _gripe(content, "verify", "looked at it")
    held = _gripe(
        content,
        "verify",
        f"resolved: {HEAD[:9]}",
        tags=(cli_gripe.HOLD_NO_AUTOCLOSE_TAG,),
    )
    other = _gripe(content, "open", f"resolved: {HEAD[:9]}")

    res = gv.run_pass(store)

    assert sorted(g for g, _ in res.live) == sorted([live, landed])
    assert [g for g, _ in res.pending] == [pending]
    assert res.no_sha == [no_sha]
    assert [g for g, _ in res.held] == [held]
    assert _status(content, live) == "done"
    assert _status(content, landed) == "done"
    assert _comments(content, live)[-1].startswith(f"resolved: {HEAD[:9]}")
    for gid, state in ((pending, "verify"), (no_sha, "verify"), (held, "verify")):
        assert _status(content, gid) == state
    assert _status(content, other) == "open"
    assert _comments(content, no_sha)[-1] == gv._NO_SHA_NOTE
    assert _comments(content, held)[-1].startswith("shipped in prod ")

    # A second pass closes nothing more and writes no second note.
    before = {g: len(_comments(content, g)) for g in (no_sha, held)}
    again = gv.run_pass(store)
    assert again.live == []
    assert {g: len(_comments(content, g)) for g in (no_sha, held)} == before


def test_dry_run_writes_nothing(store: Store, content: Content) -> None:
    live = _gripe(content, "verify", f"resolved: {HEAD[:9]}")
    res = gv.run_pass(store, dry_run=True)
    assert [g for g, _ in res.live] == [live]
    assert _status(content, live) == "verify"
    assert len(_comments(content, live)) == 1


def test_red_gate_sends_a_live_gripe_back_to_triaged(
    store: Store, content: Content
) -> None:
    psettings.set_setting(
        gates.CI_VERDICTS_KEY,
        json.dumps([{"sha": HEAD, "verdict": "red", "at": "2026-12-09T01:00:00Z"}]),
        store=store,
    )
    psettings.invalidate()
    gid = _gripe(content, "verify", f"resolved: {HEAD[:9]}")
    res = gv.run_pass(store)
    assert res.failed == [gid]
    assert _status(content, gid) == "triaged"
    assert "release gate" in _comments(content, gid)[-1]


def test_user_verify_ask_is_minted_then_closes_its_gripes(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    gid = _gripe(content, "user_verify", f"resolved: {HEAD[:9]}")
    first = gv.run_pass(store)
    assert "minted" in first.ask
    asks = [
        r
        for r in _todos(content)
        if read.value(r, "digest") == cli_gripe._UV_DIGEST_META
    ]
    assert len(asks) == 1
    ask = asks[0]
    assert read.value(ask, "verify_gripes") == [gid]
    assert "ask-user" in ask.tags and status.status(ask) == "open"
    assert "current" in gv.run_pass(store).ask

    # The gripe waited at user_verify long before the answer came.
    seed_age(content_db, record=gid, by=timedelta(hours=1), namespace="STATUS")
    content.put("todo_comment", under=ask.id, text="answer: checked, close them")
    closed = gv.run_pass(store)
    assert f"answered td{ask.id}: closed gr{gid}, ask retired" in closed.ask
    assert _status(content, gid) == "done"
    assert "user-verified after deploy" in _comments(content, gid)[-1]
    assert content.get(ask.id)[0].retired_at is not None


def test_an_applied_answer_never_closes_a_reopened_gripe(
    store: Store, content: Content
) -> None:
    """Review repro: a gripe closed through an answered ask is reopened,
    gets a sha that is not in prod and returns to user_verify. The old ask
    must not close it again."""
    gid = _gripe(content, "user_verify", f"resolved: {HEAD[:9]}")
    gv.run_pass(store)
    (ask,) = [
        r
        for r in _todos(content)
        if read.value(r, "digest") == cli_gripe._UV_DIGEST_META
    ]
    content.tag(ask.id, add=["STATUS:done"])
    assert f"closed gr{gid}" in gv.run_pass(store).ask
    assert _status(content, gid) == "done"

    content.tag(gid, add=["STATUS:open"])
    content.put("gripe_comment", under=gid, text="resolved: d0d0d0d0d (main)")
    content.tag(gid, add=["STATUS:user_verify"])
    again = gv.run_pass(store)
    assert _status(content, gid) == "user_verify"
    assert f"td{ask.id}" not in again.ask
    assert "minted" in again.ask


def test_an_answer_covers_only_states_it_saw(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    """A covered gripe that moved into user_verify after the answer waits."""
    gid = _gripe(content, "user_verify", f"resolved: {HEAD[:9]}")
    gv.run_pass(store)
    (ask,) = [
        r
        for r in _todos(content)
        if read.value(r, "digest") == cli_gripe._UV_DIGEST_META
    ]
    content.tag(ask.id, add=["STATUS:done"])
    # The ask was answered an hour before the gripe's latest move.
    seed_age(content_db, record=ask.id, by=timedelta(hours=1), namespace="STATUS")
    assert "closed none, ask retired" in gv.run_pass(store).ask
    assert _status(content, gid) == "user_verify"


def test_a_sha_from_before_the_move_into_verify_does_not_count(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    """Review repro: a gripe reopened and moved back to verify with no new
    sha comment must not close on the sha it had before."""
    gid = _gripe(content, "verify")
    old = content.put("gripe_comment", under=gid, text=f"resolved: {HEAD[:9]}")
    seed_age(content_db, record=old.id, by=timedelta(hours=1))
    res = gv.run_pass(store)
    assert res.no_sha == [gid]
    assert _status(content, gid) == "verify"


def test_an_upper_case_sha_is_the_newest_sha(store: Store, content: Content) -> None:
    gid = _gripe(
        content, "verify", f"resolved: {HEAD[:9]}", "Resolved: D0D0D0D0D (main)"
    )
    res = gv.run_pass(store)
    assert res.pending == [(gid, "d0d0d0d0d")]
    assert _status(content, gid) == "verify"


def test_verify_done_rereads_the_sha_under_the_lock(
    store: Store, content: Content
) -> None:
    """A land appends a newer sha between the list and the close: the close
    must not claim the old sha is in prod."""
    gid = _gripe(content, "verify", f"resolved: {HEAD[:9]}")
    content.put("gripe_comment", under=gid, text="resolved: d0d0d0d0d (main)")
    rec = gates.read_prod_head(store)
    assert rec is not None
    line = cli_gripe.verify_done(
        store,
        "resolved: {sha} (x)",
        [gid],
        live=lambda sha: gv.sha_live(rec, sha),
    )
    assert line == f"sha not live: gr{gid}"
    assert _status(content, gid) == "verify"


def test_verify_back_moves_only_the_verify_cohort_once(
    store: Store, content: Content
) -> None:
    from precis.utils.gripe_ops import verify_back

    done = _gripe(content, "done", f"resolved: {HEAD[:9]}")
    live = _gripe(content, "verify", f"resolved: {HEAD[:9]}")
    assert verify_back(store, "gate red", [done, live]) == f"triaged gr{live}"
    assert verify_back(store, "gate red", [live]) == ""
    assert _status(content, done) == "done"
    assert _status(content, live) == "triaged"
    assert _comments(content, live).count("gate red") == 1


def test_verify_done_skips_a_gripe_that_left_the_cohort(
    store: Store, content: Content
) -> None:
    gid = _gripe(content, "triaged", f"resolved: {HEAD[:9]}")
    line = cli_gripe.verify_done(store, "resolved: {sha} (x)", [gid])
    assert line == f"not verify: gr{gid}"
    assert _status(content, gid) == "triaged"
    assert cli_gripe.verify_done(store, "x", [999_999_999]) == "not found: gr999999999"


def test_the_old_tables_are_gone_for_the_test(
    content: Content, content_db: psycopg.Connection[Any]
) -> None:
    for table in OLD_TABLES:
        with pytest.raises(psycopg.errors.UndefinedTable), content_db.transaction():
            content_db.execute(f"SELECT 1 FROM public.{table} LIMIT 1")


def test_a_copied_database_refuses_the_old_gripe_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """scripts/prod-precis defaults the kind switch to memory: on a copied
    database the pass and the CLI's verify calls must refuse, not read stale
    old rows and fail on frozen writes."""
    import precis.content as content_api

    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    monkeypatch.setattr(content_api, "is_copied", lambda store: True)
    stub: Any = SimpleNamespace()
    with pytest.raises(cli_gripe.OldLayoutFrozen, match="does not include gripe"):
        gv.run_pass(stub)
    with pytest.raises(cli_gripe.OldLayoutFrozen):
        cli_gripe.verify_done(stub, "x", [1])
    with pytest.raises(cli_gripe.OldLayoutFrozen):
        gripe_ops.file_gripe(stub, "would touch frozen tables")
    monkeypatch.setattr(content_api, "is_copied", lambda store: False)
    cli_gripe.require_layout(stub)


@pytest.mark.parametrize(("seconds", "counts"), [(3, True), (6, False)])
def test_the_sha_slack_is_seconds_not_minutes(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    seconds: int,
    counts: bool,
) -> None:
    """Review repro: resolved: X at T, reopened, retagged into the cohort a
    few seconds later with no new sha. Core stamps comments and taggings
    with statement time, so only a comment within the few-second slack of
    the move still counts."""
    gid = _gripe(content, "auto_verify")
    old = content.put("gripe_comment", under=gid, text=f"resolved: {HEAD[:9]}")
    seed_age(content_db, record=old.id, by=timedelta(seconds=seconds))
    res = gv.run_pass(store, dry_run=True)
    assert ([g for g, _ in res.live] == [gid]) is counts
    assert (res.no_sha == [gid]) is not counts


def test_land_comments_again_when_it_moves_a_gripe_into_verify(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    """Review repro: the newest comment already names the sha but predates
    the move; land must still write one, or the verifier reads no sha."""
    from precis.workers.job_types import land_slice

    gid = _gripe(content, "open")
    old = content.put(
        "gripe_comment", under=gid, text=f"resolved: {HEAD[:9]} (main, release pending)"
    )
    seed_age(content_db, record=old.id, by=timedelta(hours=1))
    did = land_slice._resolve_gripe(store, gid, HEAD, "repair", status="auto_verify")
    assert did == ["resolved comment", "STATUS:auto_verify"]
    assert len(_comments(content, gid)) == 2
    # A retry finds it settled: no second comment, no move.
    again = land_slice._resolve_gripe(store, gid, HEAD, "repair", status="auto_verify")
    assert again == ["left STATUS:auto_verify"]
    assert len(_comments(content, gid)) == 2
    res = gv.run_pass(store)
    assert [g for g, _ in res.live] == [gid]
    assert _status(content, gid) == "done"


def test_verify_back_leaves_a_gripe_a_human_moved_to_user_verify(
    store: Store, content: Content
) -> None:
    """Red path, core: the worker selected automatic gripes; one moved to
    user_verify before verify_back ran and stays there."""
    from precis.utils.gripe_ops import verify_back

    a = _gripe(content, "auto_verify", f"resolved: {HEAD[:9]}")
    b = _gripe(content, "verify", f"resolved: {HEAD[:9]}")
    c = _gripe(content, "auto_verify", f"resolved: {HEAD[:9]}")
    content.tag(b, add=["STATUS:user_verify"])
    line = verify_back(
        store, "gate red", [a, b, c], statuses=cli_gripe.AUTO_VERIFY_STATUSES
    )
    assert line == f"triaged gr{a} gr{c}"
    assert _status(content, a) == "triaged"
    assert _status(content, b) == "user_verify"
    assert _status(content, c) == "triaged"
    assert "gate red" not in _comments(content, b)
