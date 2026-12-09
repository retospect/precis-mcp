"""Every core gripe close runs the referrer cascade (gr8887631), and the
user-verify digest ask is read by tag, not by paging every todo (gr8887632).

Three close paths reach core: the verifier's ``verify.move``, the gripe
``tag`` door adding a terminal STATUS, and a gripe comment put with a
terminal STATUS tag. Each must note the close on the gripe's referrers and
reopen a todo whose last blocker cleared, with the old cascade's skips.
The fixture is the core one of ``test_gripe_validate_core``: the old Store
doors fail the test and the old tables are renamed away.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put

import precis.content as api
from precis import settings as psettings
from precis.cli import gripe as cli_gripe
from precis.content.handler import ConnectionSource
from precis.content.kinds.gripe import GripeHandler
from precis.store import Store
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.todocore import comments, read, status
from precis.todocore import verify as core_verify
from precis.workers.job_types import gripe_validate as gv

from .test_gripe_validate_core import content as content

pytestmark = pytest.mark.db


@pytest.fixture
def relations(content_db: psycopg.Connection[Any]) -> None:
    """The copied registry's directions: related-to is symmetrical,
    blocks is the inverse name of blocked-by (``port/sql/01_registries.sql``).
    Registered before the validate fixture, which adds a plain related-to."""
    registered = registry_rows(content_db, links=True)
    for slug, inverse, symmetrical in (
        ("blocked-by", None, False),
        ("blocks", "blocked-by", False),
        ("related-to", None, True),
        ("fixed-by", None, False),
        ("fixes", "fixed-by", False),
    ):
        if slug not in registered:
            link_type_put(
                content_db, slug=slug, inverse=inverse, symmetrical=symmetrical
            )


@pytest.fixture
def core(
    relations: None,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Content:
    del relations
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    return content


@pytest.fixture
def door(core: Content, content_db: psycopg.Connection[Any]) -> GripeHandler:
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    return GripeHandler(cast(ConnectionSource, pool), actor=ACTOR)


def _gripe(content: Content, state: str = "verify") -> int:
    row = content.put("gripe", title="probe", text="probe", tags=[f"STATUS:{state}"])
    content.put("gripe_comment", under=row.id, text="resolved: abc (r1) — verified")
    return row.id


def _todo(content: Content, state: str = "open", *tags: str) -> int:
    return content.put(
        "todo", title="referrer", text="referrer", tags=[f"STATUS:{state}", *tags]
    ).id


def _notes(content: Content, id: int, gid: int) -> list[str]:
    kind = "todo_comment" if content.get(id)[0].type == "todo" else "gripe_comment"
    return [
        str(r.text)
        for r in comments.pieces(content, id, kind)
        if str(r.text).startswith(f"gr{gid} closed")
    ]


def _status(content: Content, id: int) -> str | None:
    return status.status(content.get(id)[0])


def _by_move(store: Store, content: Content, gid: int, to: str) -> None:
    del content
    with store.pool.connection() as conn:
        assert core_verify.move(conn, gid, "resolved: abc (r1) — verified", to) == (
            "moved"
        )


def _by_tag(door: GripeHandler) -> Callable[[Store, Content, int, str], None]:
    def close(store: Store, content: Content, gid: int, to: str) -> None:
        del store, content
        door.tag(id=gid, add=[f"STATUS:{to}"])

    return close


def _by_comment(door: GripeHandler) -> Callable[[Store, Content, int, str], None]:
    def close(store: Store, content: Content, gid: int, to: str) -> None:
        del store, content
        door.put(id=gid, text="resolved: abc (r1) — verified", tags=[f"STATUS:{to}"])

    return close


@pytest.fixture(params=["move", "tag", "comment"])
def close(
    request: pytest.FixtureRequest, door: GripeHandler
) -> Callable[[Store, Content, int, str], None]:
    return {
        "move": _by_move,
        "tag": _by_tag(door),
        "comment": _by_comment(door),
    }[request.param]


@pytest.mark.parametrize("to", ["done", "wontfix"])
def test_a_close_notes_referrers_and_reopens_the_blocked_todo(
    store: Store,
    core: Content,
    close: Callable[[Store, Content, int, str], None],
    to: str,
) -> None:
    gid = _gripe(core)
    blocked = _todo(core, "blocked")
    core.link(blocked, "blocked-by", gid)
    related = _todo(core)
    core.link(related, "related-to", gid)
    fixer = core.put("gripe", title="fixer", text="fixer", tags=["STATUS:open"]).id
    core.link(fixer, "fixes", gid)
    waiter = _todo(core, "open", f"waiting-for:gr{gid}")

    close(store, core, gid, to)

    assert _status(core, gid) == to
    assert _notes(core, blocked, gid) == [f"gr{gid} closed ({to}) — next: unblocked"]
    assert _status(core, blocked) == "open"
    note = f"gr{gid} closed ({to}) — next: re-evaluate"
    assert {
        name: _notes(core, id, gid)
        for name, id in (("related", related), ("fixer", fixer), ("waiter", waiter))
    } == {"related": [note], "fixer": [note], "waiter": [note]}
    assert f"waiting-for:gr{gid}" in core.get(waiter)[0].tags


def test_a_live_second_blocker_keeps_the_todo_blocked(
    store: Store, core: Content, close: Callable[[Store, Content, int, str], None]
) -> None:
    gid, other = _gripe(core), _gripe(core, "open")
    tid = _todo(core, "blocked")
    core.link(tid, "blocked-by", gid)
    core.link(tid, "blocked-by", other)

    close(store, core, gid, "done")

    assert _notes(core, tid, gid)[-1].endswith("next: re-evaluate")
    assert _status(core, tid) == "blocked"


def test_terminal_referrers_get_no_note(
    store: Store, core: Content, close: Callable[[Store, Content, int, str], None]
) -> None:
    gid = _gripe(core)
    done = _todo(core, "done")
    core.link(done, "fixes", gid)
    waiter = _todo(core, "done", f"waiting-for:gr{gid}")
    closed = _gripe(core, "done")
    core.link(closed, "related-to", gid)

    close(store, core, gid, "done")

    for id in (done, waiter, closed):
        assert _notes(core, id, gid) == []


def test_a_reclose_after_an_intervening_comment_posts_no_second_note(
    store: Store, core: Content, close: Callable[[Store, Content, int, str], None]
) -> None:
    gid = _gripe(core)
    tid = _todo(core)
    core.link(tid, "related-to", gid)

    close(store, core, gid, "wontfix")
    core.put("todo_comment", under=tid, text="unrelated comment after the close")
    close(store, core, gid, "done")

    assert len(_notes(core, tid, gid)) == 1


def test_a_referrer_closing_on_its_own_resolved_gets_no_note(
    store: Store, core: Content, close: Callable[[Store, Content, int, str], None]
) -> None:
    gid = _gripe(core)
    other = core.put("gripe", title="other", text="other", tags=["STATUS:open"]).id
    core.put("gripe_comment", under=other, text="resolved: wontfix — superseded")
    core.link(other, "supersedes", gid)

    close(store, core, gid, "done")

    texts = [str(r.text) for r in comments.pieces(core, other, "gripe_comment")]
    assert texts[-1] == "resolved: wontfix — superseded"
    assert _notes(core, other, gid) == []


def test_a_non_terminal_move_runs_no_cascade(store: Store, core: Content) -> None:
    gid = _gripe(core, "verify")
    tid = _todo(core, "blocked")
    core.link(tid, "blocked-by", gid)
    with store.pool.connection() as conn:
        assert core_verify.move(conn, gid, "gate red", "triaged") == "moved"
    assert _notes(core, tid, gid) == []
    assert _status(core, tid) == "blocked"


@pytest.mark.parametrize("via", ["tag", "comment"])
def test_a_close_that_does_not_stick_runs_no_cascade(
    core: Content, door: GripeHandler, via: str
) -> None:
    """Review repro: Content applies additions in order, so done then open
    leaves the gripe open. No close notice, and the real close later still
    posts one."""
    gid = _gripe(core)
    tid = _todo(core)
    core.link(tid, "related-to", gid)
    both = ["STATUS:done", "STATUS:open"]
    if via == "tag":
        door.tag(id=gid, add=both)
    else:
        door.put(id=gid, text="resolved: not yet", tags=both)
    assert _status(core, gid) == "open"
    assert _notes(core, tid, gid) == []

    door.tag(id=gid, add=["STATUS:done"])
    assert _notes(core, tid, gid) == [f"gr{gid} closed (done) — next: re-evaluate"]


@pytest.mark.parametrize("rel", ["related-to", "blocks"])
def test_a_referrer_linked_in_the_closing_put_hears_the_close(
    core: Content, door: GripeHandler, rel: str
) -> None:
    """Review repro: a comment put that closes the gripe and links it to a
    todo in one call. The todo is newer than the gripe, so a symmetrical
    related-to is stored gripe to todo, and blocks is the inverse name of
    the todo's blocked-by."""
    gid = _gripe(core)
    tid = _todo(core, "blocked")
    door.put(
        id=gid,
        text="resolved: abc (r1) — verified",
        tags=["STATUS:done"],
        link=tid,
        rel=rel,
    )
    step = "unblocked" if rel == "blocks" else "re-evaluate"
    assert _notes(core, tid, gid) == [f"gr{gid} closed (done) — next: {step}"]
    assert _status(core, tid) == ("open" if rel == "blocks" else "blocked")


def test_a_blocker_hidden_from_the_closer_keeps_the_todo_blocked(
    core: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review repro: the door's Content is scoped to the caller, who sees
    the gripe and the todo but not the todo's other open blocker."""
    gid = core.put("gripe", title="g", text="g", tags=["STATUS:verify"], owner=ACTOR).id
    core.put("gripe_comment", under=gid, text="resolved: abc (r1) — verified")
    tid = core.put("todo", title="t", text="t", tags=["STATUS:blocked"], owner=ACTOR).id
    core.link(tid, "blocked-by", gid)
    content_db.execute(
        "INSERT INTO core.actor (slug) VALUES (%s) ON CONFLICT DO NOTHING",
        ("someone-else",),
    )
    hidden = Content(content_db, actor="someone-else").put(
        "gripe", title="hidden", text="hidden", tags=["STATUS:open"]
    )
    core.link(tid, "blocked-by", hidden.id)
    if "group" not in registry_rows(content_db):
        register_type(content_db, type="group", code="grp")
    if "in-group" not in registry_rows(content_db, links=True):
        link_type_put(content_db, slug="in-group")
    scoped = Content(content_db, actor=ACTOR, viewer=ACTOR, groups=[])
    assert not scoped.get(hidden.id) and scoped.get(tid)
    monkeypatch.setattr(api, "bind", lambda connection, **kw: scoped)
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    GripeHandler(cast(ConnectionSource, pool), actor=ACTOR).tag(
        id=gid, add=["STATUS:done"]
    )
    assert _status(core, tid) == "blocked"
    assert _notes(core, tid, gid) == [f"gr{gid} closed (done) — next: re-evaluate"]


def test_the_note_copies_no_gripe_text(
    store: Store, core: Content, close: Callable[[Store, Content, int, str], None]
) -> None:
    """Review repro: a referrer can be readable by people who cannot read
    the gripe, so its text must not travel onto the referrer."""
    gid = core.put("gripe", title="g", text="g", tags=["STATUS:verify"]).id
    core.put("gripe_comment", under=gid, text="secret: the staging password")
    core.put("gripe_comment", under=gid, text="resolved: abc (r1) — verified")
    tid = _todo(core)
    core.link(tid, "related-to", gid)
    close(store, core, gid, "done")
    (note,) = _notes(core, tid, gid)
    assert "secret" not in note and "resolved:" not in note


# ── gr8887632: the digest ask is read by tag ────────────────────────────


@pytest.fixture
def finds(
    core: Content, monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[dict[str, Any]]]:
    """Every ``find`` call's arguments, on any Content."""
    seen: list[dict[str, Any]] = []
    original = Content.find

    def spy(self: Content, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return original(self, **kwargs)

    monkeypatch.setattr(Content, "find", spy)
    yield seen


def _asks(content: Content) -> list[int]:
    rows = content.find(types="todo", limit=100)
    assert isinstance(rows, list)
    return [r.id for r in rows if read.value(r, "digest") == cli_gripe._UV_DIGEST_META]


def _forget_tag(store: Store, content: Content, ask: int) -> None:
    """Put the ask back to its state before the tag was deployed."""
    content.tag(ask, remove=[cli_gripe.UV_DIGEST_TAG])
    psettings.clear_setting(cli_gripe.UV_RECONCILED_KEY, store=store)


def _todo_pages(seen: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Finds that list todos without a tag filter: a page of every todo."""
    return [
        call
        for call in seen
        if call.get("types") in ("todo", ["todo"]) and not call.get("tags")
    ]


def test_the_ask_lookup_does_not_page_every_todo(
    store: Store, core: Content, finds: list[dict[str, Any]]
) -> None:
    for _ in range(3):
        _todo(core)
    gid = _gripe(core, "user_verify")
    assert "minted" in gv.run_pass(store).ask
    (ask,) = _asks(core)

    finds.clear()
    assert gv._has_live_ask(store)
    assert "current" in gv.run_pass(store).ask
    assert _todo_pages(finds) == []
    assert cli_gripe.UV_DIGEST_TAG in core.get(ask)[0].tags
    assert gid


def test_an_ask_minted_before_the_tag_is_found_and_tagged(
    store: Store, core: Content, finds: list[dict[str, Any]]
) -> None:
    gid = _gripe(core, "user_verify")
    gv.run_pass(store)
    (ask,) = _asks(core)
    # An ask minted before the tag existed carries only ask-user.
    _forget_tag(store, core, ask)

    finds.clear()
    assert gv._has_live_ask(store)
    assert "current" in gv.run_pass(store).ask
    assert _todo_pages(finds) == []
    assert _asks(core) == [ask]
    assert cli_gripe.UV_DIGEST_TAG in core.get(ask)[0].tags
    assert gid


def test_an_unrelated_tagged_todo_does_not_hide_a_legacy_ask(
    store: Store, core: Content
) -> None:
    """Review repro: a todo carrying the tag but no digest must not stop
    the legacy read, or the legacy ask is missed and a duplicate minted."""
    gid = _gripe(core, "user_verify")
    gv.run_pass(store)
    (ask,) = _asks(core)
    _forget_tag(store, core, ask)
    _todo(core, "open", cli_gripe.UV_DIGEST_TAG)

    assert "current" in gv.run_pass(store).ask
    assert _asks(core) == [ask]
    assert cli_gripe.UV_DIGEST_TAG in core.get(ask)[0].tags
    assert gid


def test_idle_passes_do_not_read_ask_user_once_reconciled(
    store: Store, core: Content, finds: list[dict[str, Any]]
) -> None:
    """Review repro: once the legacy asks are tagged, a pass with no live
    ask reads only the tag, however often it runs."""
    for _ in range(3):
        _todo(core, "open", "ask-user")
    gv.run_pass(store)
    for _ in range(3):
        finds.clear()
        gv.run_pass(store)
        assert not [c for c in finds if "ask-user" in (c.get("tags") or ())]
